"""Tenant-scoped chunk retrieval (G2.2, G2.3; ADR-0025, ADR-0026). No HTTP endpoint yet (G2.4).

The query is prepared like document text (``chunking.normalize``) and embedded off the event loop
by the same model the ingest-worker uses for documents. The vector store is searched with the
caller's tenant filter, and the chunk text is then loaded from PostgreSQL in the caller's tenant
context. Only chunks of live documents whose ingestion is ``ready`` with the same embedding model
and size are returned. A vector hit that does not load (another tenant's, a deleted document's,
or a stale point) is dropped, so a wrong filter in the vector store alone could never expose text.

**Trust (G2.10).** Quarantined documents are never returned: they are excluded from the vector
search (so they don't take result slots) and, authoritatively, by the PostgreSQL query. Every
result carries its document's trust level (``clean``, ``flagged``, ``approved`` or ``unscreened``)
so callers can show it; query-time screening applies to all of them regardless.

**Second hop (G3.5 B1, reworked in the G3.5 follow-up).** With ``second_hop``, one deterministic
follow-up search runs after the first: its query is the *bridging sentence* of the best first-hop
chunk (the sentence sharing the most content words with the question), so a question like "who
approves overtime?" whose first hop finds "overtime is approved by the depot manager" can also
reach the document naming the depot manager.

**The first hop is never displaced.** Its ``limit`` results are returned unchanged and in order.
Linked evidence is *added* after them, in at most ``EXTRA_SLOTS`` extra results, so a response
holds up to ``limit + EXTRA_SLOTS`` chunks. (The first version merged the second hop into the last
two of ``limit`` slots by score. Scores of the two searches are not comparable, and on
``rag_quality_v2`` g01 a second-hop chunk pushed out the only chunk of a needed document.) A
second-hop chunk is added only when it

* comes from a document the response does not contain yet,
* matches the bridging sentence at least ``SECOND_HOP_RATIO`` times as strongly as the best
  first-hop chunk matches the question, and
* matches it more strongly than the weakest first-hop result matches the question.

On the development sets this keeps the one useful addition and drops about nine in ten of the
others, which would only have been distractors for the model.

**Exact terms (G3.5 follow-up).** With ``lexical``, PostgreSQL full-text search (migration 0019)
looks for the question's words in the workspace's chunks. A sentence embedding gives little weight
to a rare name or identifier in a long list ("the battery swap station is Project Saltmarsh"), so
such a chunk can miss the dense top results entirely. One lexical chunk is added, in an extra
slot, when it comes from a new document, carries at least ``LEXICAL_MIN_SHARE`` of the question's
rarity-weighted terms, and at least ``LEXICAL_MARGIN`` times the share of every chunk already
retrieved. When a lexical chunk was added, the second hop bridges from it (it is the passage that
names the thing asked about). The second hop also searches lexically, for the words the bridging
sentence *adds* to the question (the name it introduces, such as "Saltmarsh"): the passage the
sentence came from holds all of the sentence's own words, so searching for those would only find
it again. Dense ranking is never re-ordered by lexical scores.

Every result records which hop found it and how (``found_by``). The same tenant context,
quarantine exclusion and PostgreSQL check apply to every search. No model is involved and nothing
about the question is stored.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from typing import Final, Protocol

from nexus.core.tenancy import TenantContext, TenantDatabase
from nexus.core.vectorstore import TenantVectorStore
from nexus.modules.documents import repository as repo
from nexus.modules.documents.chunking import normalize
from nexus.modules.documents.embeddings import Embedder

MAX_QUERY_CHARS: Final = 2000
MAX_RESULTS: Final = 20
# Results that may be added after the first hop's ``limit``: at most one exact-term match for the
# question, and the rest for the second hop (exact-term matches first, then dense).
EXTRA_SLOTS: Final = 3
# A second-hop chunk must match its query this strongly relative to the best first-hop match.
SECOND_HOP_RATIO: Final = 0.9
# A lexical chunk must carry this share of the query's rarity-weighted terms, and this many times
# the share of any chunk already retrieved.
LEXICAL_MIN_SHARE: Final = 0.5
LEXICAL_MARGIN: Final = 1.25
MAX_LEXICAL_TERMS: Final = 24
FOUND_BY_DENSE: Final = "semantic"
FOUND_BY_LEXICAL: Final = "lexical"
_WORD: Final = re.compile(r"[a-z0-9]+")
_SENTENCE: Final = re.compile(r"(?<=[.!?])\s+|\n+")
_FUNCTION_WORDS: Final = frozenset(
    [
        "the",
        "a",
        "an",
        "of",
        "to",
        "in",
        "on",
        "for",
        "and",
        "or",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "by",
        "with",
        "at",
        "from",
        "as",
        "that",
        "this",
        "these",
        "those",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "when",
        "where",
        "why",
        "how",
        "does",
        "do",
        "did",
        "can",
        "could",
        "should",
        "would",
        "will",
        "has",
        "have",
        "had",
        "it",
        "its",
        "into",
        "than",
        "then",
        "there",
        "their",
        "they",
        "them",
        "you",
        "your",
    ]
)


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    filename: str
    chunk_index: int
    char_start: int
    char_end: int
    content: str
    score: float
    trust_level: str = repo.UNSCREENED
    hop: int = 1  # G3.5 B1: 1 = found by the question, 2 = by the bridging sentence
    # "semantic" (vector search; ``score`` is the cosine similarity) or "lexical" (full-text
    # search; ``score`` is the share of the query's weighted terms the chunk contains).
    found_by: str = FOUND_BY_DENSE


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if len(w) > 2 and w not in _FUNCTION_WORDS}


def bridging_sentence(question: str, passage: str) -> str | None:
    """The passage sentence sharing the most content words with the question (first on ties).

    None when no sentence shares any: then a second hop could only repeat the first.
    """
    wanted = _content_words(question)
    best, best_overlap = None, 0
    for sentence in _SENTENCE.split(passage):
        text = sentence.strip()
        if len(text) < 15:
            continue
        overlap = len(_content_words(text) & wanted)
        if overlap > best_overlap:
            best, best_overlap = text[:MAX_QUERY_CHARS], overlap
    return best


def lexical_terms(text: str) -> list[str]:
    """The text's distinct content words, in order (lower-case letters and digits only)."""
    seen: dict[str, None] = {}
    for word in _WORD.findall(text.lower()):
        if len(word) > 2 and word not in _FUNCTION_WORDS:
            seen.setdefault(word)
    return list(seen)[:MAX_LEXICAL_TERMS]


def second_hop_additions(
    first: list[RetrievedChunk], second: list[RetrievedChunk], *, present: set[uuid.UUID]
) -> list[RetrievedChunk]:
    """Second-hop chunks worth adding after the first hop (best first; see the module docstring).

    ``present`` holds the documents the response already contains. Nothing is ever removed from
    ``first``.
    """
    if not first:
        return []
    strongest, weakest = first[0].score, first[-1].score
    documents = set(present)
    added: list[RetrievedChunk] = []
    for chunk in second:
        if chunk.document_id in documents:
            continue
        if chunk.score < SECOND_HOP_RATIO * strongest or chunk.score <= weakest:
            continue
        documents.add(chunk.document_id)
        added.append(chunk)
    return added


class RetrievalScope(Protocol):
    """Whose documents to search: a request's Principal, or a tenant task's scope (Phase 5).

    Only the tenant and its database context are used; RLS confines every read to that tenant.
    """

    @property
    def tenant_id(self) -> uuid.UUID: ...

    def tenant_context(self) -> TenantContext: ...


class ChunkRetriever:
    def __init__(self, db: TenantDatabase, vectors: TenantVectorStore, embedder: Embedder) -> None:
        self.db = db
        self.vectors = vectors
        self.embedder = embedder

    async def retrieve(
        self,
        principal: RetrievalScope,
        query: str,
        *,
        limit: int = 5,
        second_hop: bool = False,
        lexical: bool = False,
    ) -> list[RetrievedChunk]:
        """The first hop's ``limit`` results, then at most ``EXTRA_SLOTS`` linked additions."""
        query = normalize(query).strip()
        if not query or len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"query must be 1 to {MAX_QUERY_CHARS} characters")
        if not 1 <= limit <= MAX_RESULTS:
            raise ValueError(f"limit must be between 1 and {MAX_RESULTS}")
        async with self.db.scoped(principal.tenant_context()) as session:
            excluded = await repo.quarantined_documents(session)
        first = await self._search(principal, query, limit=limit, excluded=excluded, hop=1)
        if not first or not (second_hop or lexical):
            return first
        extras: list[RetrievedChunk] = []
        named = await self._lexical(principal, query, first, hop=1) if lexical else None
        if named is not None:
            extras.append(named)
        if second_hop and limit > 1:
            # The passage naming the thing asked about is the better bridge when there is one.
            bridge = bridging_sentence(query, (named or first[0]).content)
            if bridge is not None:
                extras.extend(
                    await self._second_hop(
                        principal, query, bridge, first, extras, excluded=excluded, lexical=lexical
                    )
                )
        return [*first, *extras[:EXTRA_SLOTS]]

    async def _second_hop(
        self,
        principal: RetrievalScope,
        query: str,
        bridge: str,
        first: list[RetrievedChunk],
        extras: list[RetrievedChunk],
        *,
        excluded: list[uuid.UUID],
        lexical: bool,
    ) -> list[RetrievedChunk]:
        """Additions found from the bridging sentence: an exact-term match first, then dense."""
        found: list[RetrievedChunk] = []
        if lexical:
            # Only what the bridging sentence adds to the question (see the module docstring).
            asked = set(lexical_terms(query))
            added = [t for t in lexical_terms(bridge) if t not in asked]
            for _ in range(min(2, EXTRA_SLOTS - len(extras))):
                named = await self._lexical(
                    principal, " ".join(added), [*first, *extras, *found], hop=2
                )
                if named is None:
                    break
                found.append(named)
        second = await self._search(principal, bridge, limit=len(first), excluded=excluded, hop=2)
        present = {c.document_id for c in [*first, *extras, *found]}
        found.extend(second_hop_additions(first, second, present=present))
        return found

    async def _lexical(
        self, principal: RetrievalScope, query: str, have: list[RetrievedChunk], *, hop: int
    ) -> RetrievedChunk | None:
        """One chunk of a new document that holds the query's rare terms, or None."""
        terms = lexical_terms(query)
        if not terms:
            return None
        known = {c.chunk_id for c in have}
        async with self.db.scoped(principal.tenant_context()) as session:
            hits = await repo.lexical_search(
                session,
                terms,
                limit=1 + len(have),
                have=list(known),
                embedding_model=self.embedder.model_id,
                embedding_dim=self.embedder.dim,
            )
            documents = {c.document_id for c in have}
            # The lead is measured against passages of *other* documents already present: for a
            # second-hop query the bridging passage itself naturally holds the words.
            best_known = max((h.share for h in hits if h.chunk_id in known), default=0.0)
            if hop == 2:
                best_known = 0.0
            candidate = next((h for h in hits if h.chunk_id not in known), None)
            if (
                candidate is None
                or candidate.document_id in documents
                or candidate.share < LEXICAL_MIN_SHARE
                or candidate.share < LEXICAL_MARGIN * best_known
            ):
                return None
            stored = await repo.load_chunks(
                session,
                [candidate.chunk_id],
                embedding_model=self.embedder.model_id,
                embedding_dim=self.embedder.dim,
            )
        chunk = stored.get(candidate.chunk_id)
        if chunk is None or chunk.document_id != candidate.document_id:
            return None
        return RetrievedChunk(
            chunk_id=chunk.id,
            document_id=chunk.document_id,
            filename=chunk.filename,
            chunk_index=chunk.chunk_index,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            content=chunk.content,
            score=round(candidate.share, 4),
            trust_level=chunk.trust_level,
            hop=hop,
            found_by=FOUND_BY_LEXICAL,
        )

    async def _search(
        self,
        principal: RetrievalScope,
        query: str,
        *,
        limit: int,
        excluded: list[uuid.UUID],
        hop: int,
    ) -> list[RetrievedChunk]:
        # Embedding errors (e.g. EmbeddingModelUnavailableError) propagate: there is no fallback.
        (vector,) = await asyncio.to_thread(self.embedder.embed, [query])
        hits = await self.vectors.search(
            principal.tenant_id,
            embedding_model=self.embedder.model_id,
            dim=self.embedder.dim,
            vector=vector,
            limit=limit,
            exclude_documents=excluded,
        )
        async with self.db.scoped(principal.tenant_context()) as session:
            stored = await repo.load_chunks(
                session,
                [hit.chunk_id for hit in hits],
                embedding_model=self.embedder.model_id,
                embedding_dim=self.embedder.dim,
            )
        results: list[RetrievedChunk] = []
        for hit in hits:
            chunk = stored.get(hit.chunk_id)
            if chunk is None or chunk.document_id != hit.document_id:
                continue
            results.append(
                RetrievedChunk(
                    chunk_id=chunk.id,
                    document_id=chunk.document_id,
                    filename=chunk.filename,
                    chunk_index=chunk.chunk_index,
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                    content=chunk.content,
                    score=hit.score,
                    trust_level=chunk.trust_level,
                    hop=hop,
                )
            )
        return results
