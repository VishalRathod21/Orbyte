"""Document question answering: retrieve, then answer through the gateway (task G2.4, ADR-0027).

1. **Retrieve** with :class:`ChunkRetriever`: the question is embedded by the same local model as
   the documents, Qdrant is searched with the caller's tenant filter, and chunk text is loaded
   from PostgreSQL under the caller's row-level security, for live documents whose ingestion is
   ``ready`` with the same model and size. The tenant comes only from the authenticated principal;
   requests carry no document ids, chunk ids or filters.
2. **Select** whole chunks, best first, within ``rag_context_max_chars``.
3. **Answer** through :meth:`GatewayService.chat`, the only way to a model: the gateway applies
   its privacy gate, concurrency limit, deadline, single-retry rule and usage recording. Before
   calling it, a workspace that has not enabled external inference gets no external call at all:
   the response then carries the excerpts and citations with ``answer.status = not_generated``,
   never an answer from another source.

There is no fallback model, provider or embedder. Gateway errors (429, 502, 503, 504, ...) end the
request with the gateway's own error.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import Final, Literal

from nexus.core.config import ConfigurationError
from nexus.core.logging import get_logger
from nexus.core.metrics import RAG_ANSWERS, RAG_PASSAGES
from nexus.core.security.principal import Principal
from nexus.core.vectorstore import VectorStoreError, VectorStoreUnavailableError
from nexus.modules.documents.embeddings import EmbeddingError, EmbeddingModelUnavailableError
from nexus.modules.documents.retrieval import FOUND_BY_LEXICAL, ChunkRetriever, RetrievedChunk
from nexus.modules.gateway.errors import (
    ExternalInferenceNotEnabledError,
    ModelNotFoundError,
    QualityModelsNotEnabledError,
)
from nexus.modules.gateway.model_routes import ModelRoute
from nexus.modules.gateway.service import ChatCommand, ChatOutcome, GatewayService
from nexus.modules.rag.errors import (
    EmbeddingFailedError,
    EmbeddingModelUnavailableResponseError,
    RetrievalFailedError,
    RetrievalNotConfiguredError,
    VectorStoreUnavailableResponseError,
)
from nexus.modules.rag.prompt import (
    Source,
    build_messages,
    parse_answer,
    profile_for,
    select_sources,
)
from nexus.modules.rag.validation import validate

log = get_logger(__name__)

MAX_LIMIT: Final = 10
DEFAULT_LIMIT: Final = 5
EXCERPT_CHARS: Final = 300

Mode = Literal["answer", "retrieve"]
AnswerStatus = Literal["answered", "insufficient_evidence", "no_evidence", "not_generated"]
NotGeneratedReason = Literal[
    "retrieval_only", "no_model_configured", "external_inference_disabled", "no_relevant_documents"
]


@dataclass(frozen=True, slots=True)
class RagQuery:
    question: str
    limit: int = DEFAULT_LIMIT
    mode: Mode = "answer"
    model: str | None = None  # a gateway alias; None = the configured default
    # Phase 3: earlier (question, answer) turns of a conversation; retrieval ignores them.
    history: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Citation:
    label: str
    chunk: RetrievedChunk
    cited: bool  # the answer cites this label
    # G2.8 screening of what the model was shown: "instructions_withheld", "superseded".
    flags: tuple[str, ...] = ()

    @property
    def excerpt(self) -> str:
        return self.chunk.content[:EXCERPT_CHARS]


@dataclass(frozen=True, slots=True)
class Answer:
    status: AnswerStatus
    text: str | None = None
    reason: NotGeneratedReason | None = None
    outcome: ChatOutcome | None = None  # set when a model was called
    # G2.8: cited answer sentences that the cited sources do not support (lexical check).
    unsupported_sentences: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RagResult:
    answer: Answer
    citations: list[Citation]
    embedding_model: str
    limit: int
    candidates: int  # chunks retrieved before the score filter and the context budget


def _count(status: str, sources: Sequence[Source], *, streamed: bool) -> None:
    """Phase 4 metrics: answer statuses and how the shown passages were found."""
    RAG_ANSWERS.inc(status=status, streamed="true" if streamed else "false")
    for source in sources:
        RAG_PASSAGES.inc(found_by=source.chunk.found_by, hop=str(source.chunk.hop))


class RagService:
    def __init__(
        self,
        retriever: ChunkRetriever | None,
        gateway: GatewayService,
        *,
        default_model: str | None,
        context_max_chars: int,
        max_output_tokens: int,
        min_score: float,
        temperature: float | None = None,
        second_hop: bool = False,
        lexical: bool = False,
    ) -> None:
        default_route = gateway.routes.get(default_model) if default_model else None
        if default_route is not None and default_route.quality:
            # G2.12 (ADR-0034): a quality model is never the default; making one the default is
            # an explicit routes-file change (its tier to "standard"), not a side effect.
            raise ConfigurationError(
                'NEXUS_RAG_MODEL_ALIAS names a tier = "quality" route; the default answer model '
                "must be a standard route"
            )
        self.retriever = retriever
        self.gateway = gateway
        self.default_model = default_model
        self.context_max_chars = context_max_chars
        self.max_output_tokens = max_output_tokens
        self.min_score = min_score
        self.temperature = temperature
        self.second_hop = second_hop
        self.lexical = lexical

    async def query(self, principal: Principal, query: RagQuery, *, request_id: str) -> RagResult:
        retriever = self.retriever
        if retriever is None:
            raise RetrievalNotConfiguredError()
        if not 1 <= query.limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        chunks = await self._retrieve(retriever, principal, query)
        # The score floor is a cosine similarity; a lexical result's score is a term share and
        # has already passed its own thresholds.
        relevant = [
            c for c in chunks if c.found_by == FOUND_BY_LEXICAL or c.score >= self.min_score
        ]
        sources = select_sources(relevant, max_chars=self.context_max_chars)
        answer = await self._answer(principal, query, sources, request_id=request_id)
        cited = answer.outcome is not None and answer.status == "answered"
        parsed_cited = parse_answer(answer.text or "", sources).cited if cited else frozenset[str]()
        result = RagResult(
            answer=answer,
            citations=[
                Citation(s.label, s.chunk, s.label in parsed_cited, s.screened.flags)
                for s in sources
            ],
            embedding_model=retriever.embedder.model_id,
            limit=query.limit,
            candidates=len(chunks),
        )
        _count(answer.status, sources, streamed=False)
        # Counts and states only: never the question, the document text or the answer.
        log.info(
            "rag_query",
            mode=query.mode,
            candidates=len(chunks),
            used=len(sources),
            second_hop_used=sum(1 for s in sources if s.chunk.hop == 2),
            lexical_used=sum(1 for s in sources if s.chunk.found_by == FOUND_BY_LEXICAL),
            answer_status=answer.status,
            reason=answer.reason,
            model_alias=answer.outcome.route.alias if answer.outcome else None,
            cited=len(parsed_cited),
        )
        return result

    # ------------------------------------------------------------------ streaming (Phase 3)

    async def query_stream(
        self, principal: Principal, query: RagQuery, *, request_id: str
    ) -> AsyncGenerator[str | RagResult, None]:
        """Like :meth:`query`, yielding the answer text as it is generated, then the result.

        The result's answer is parsed and validated exactly as in :meth:`query`: a streamed text
        that turns out to be a decline ends with ``insufficient_evidence``, and the caller must
        show the final status, not the streamed draft. Without a model call (no evidence,
        retrieval only, local-only workspace and an external model) only the result is yielded.
        """
        retriever = self.retriever
        if retriever is None:
            raise RetrievalNotConfiguredError()
        if not 1 <= query.limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        chunks = await self._retrieve(retriever, principal, query)
        relevant = [
            c for c in chunks if c.found_by == FOUND_BY_LEXICAL or c.score >= self.min_score
        ]
        sources = select_sources(relevant, max_chars=self.context_max_chars)
        alias = query.model or self.default_model
        early = await self._without_model(principal, query, sources, alias)
        if early is not None:
            yield self._result(retriever, query, chunks, sources, early)
            return
        assert alias is not None  # noqa: S101 - _without_model returns an answer otherwise
        route = self.gateway.routes.get(alias)
        assert route is not None  # noqa: S101 - checked by _without_model
        command = self._command(query, sources, alias, route)
        outcome: ChatOutcome | None = None
        try:
            async with aclosing(
                self.gateway.chat_stream(principal, command, request_id=request_id)
            ) as items:
                async for item in items:
                    if isinstance(item, ChatOutcome):
                        outcome = item
                    else:
                        yield item
        except ExternalInferenceNotEnabledError:
            answer = Answer("not_generated", reason="external_inference_disabled")
            yield self._result(retriever, query, chunks, sources, answer)
            return
        assert outcome is not None  # noqa: S101 - the gateway always ends with the outcome
        answer = self._interpret(query, sources, outcome, alias)
        yield self._result(retriever, query, chunks, sources, answer)

    def _result(
        self,
        retriever: ChunkRetriever,
        query: RagQuery,
        chunks: list[RetrievedChunk],
        sources: Sequence[Source],
        answer: Answer,
    ) -> RagResult:
        cited = answer.outcome is not None and answer.status == "answered"
        parsed_cited = parse_answer(answer.text or "", sources).cited if cited else frozenset[str]()
        _count(answer.status, sources, streamed=True)
        log.info(
            "rag_query",
            mode=query.mode,
            candidates=len(chunks),
            used=len(sources),
            answer_status=answer.status,
            reason=answer.reason,
            model_alias=answer.outcome.route.alias if answer.outcome else None,
            cited=len(parsed_cited),
            streamed=True,
        )
        return RagResult(
            answer=answer,
            citations=[
                Citation(s.label, s.chunk, s.label in parsed_cited, s.screened.flags)
                for s in sources
            ],
            embedding_model=retriever.embedder.model_id,
            limit=query.limit,
            candidates=len(chunks),
        )

    async def _without_model(
        self, principal: Principal, query: RagQuery, sources: Sequence[Source], alias: str | None
    ) -> Answer | None:
        """The answer when no model is called, or None when one must be (same rules as _answer)."""
        if not sources:
            return Answer("no_evidence", reason="no_relevant_documents")
        if query.mode == "retrieve" or alias is None:
            reason: NotGeneratedReason = (
                "retrieval_only" if query.mode == "retrieve" else "no_model_configured"
            )
            return Answer("not_generated", reason=reason)
        route = self.gateway.routes.get(alias)
        if route is None:
            raise ModelNotFoundError()
        if route.external and not await self.gateway.external_inference_enabled(principal):
            return Answer("not_generated", reason="external_inference_disabled")
        if route.quality and not await self.gateway.quality_models_enabled(principal):
            raise QualityModelsNotEnabledError()
        return None

    def _command(
        self, query: RagQuery, sources: Sequence[Source], alias: str, route: ModelRoute
    ) -> ChatCommand:
        return ChatCommand(
            model=alias,
            messages=build_messages(
                query.question, sources, profile=profile_for(route), history=query.history
            ),
            max_output_tokens=self.max_output_tokens,
            temperature=self.temperature if route.temperature else None,
        )

    def _interpret(
        self, query: RagQuery, sources: Sequence[Source], outcome: ChatOutcome, alias: str
    ) -> Answer:
        parsed = parse_answer(outcome.result.content, sources)
        if parsed.insufficient:
            log.info("rag_answer_declined", declined_by=parsed.declined_by, model_alias=alias)
            return Answer("insufficient_evidence", text=parsed.text, outcome=outcome)
        checked = validate(parsed.text or "", sources, question=query.question)
        return Answer(
            "answered", text=parsed.text, outcome=outcome,
            unsupported_sentences=checked.unsupported,
        )  # fmt: skip

    async def _retrieve(
        self, retriever: ChunkRetriever, principal: Principal, query: RagQuery
    ) -> list[RetrievedChunk]:
        try:
            # Only the enabled options are passed, so a retriever written before them still fits.
            options: dict[str, bool] = {}
            if self.second_hop:  # G3.5 B1
                options["second_hop"] = True
            if self.lexical:  # G3.5 follow-up
                options["lexical"] = True
            return await retriever.retrieve(principal, query.question, limit=query.limit, **options)
        except EmbeddingModelUnavailableError:
            log.error("rag_embedding_model_unavailable")
            raise EmbeddingModelUnavailableResponseError() from None
        except EmbeddingError:
            raise EmbeddingFailedError() from None
        except VectorStoreUnavailableError:
            raise VectorStoreUnavailableResponseError() from None
        except VectorStoreError:
            raise RetrievalFailedError() from None

    async def _answer(
        self,
        principal: Principal,
        query: RagQuery,
        sources: Sequence[Source],
        *,
        request_id: str,
    ) -> Answer:
        alias = query.model or self.default_model
        if not sources:
            # Nothing to ground an answer on: the model is not called at all.
            return Answer("no_evidence", reason="no_relevant_documents")
        if query.mode == "retrieve" or alias is None:
            reason: NotGeneratedReason = (
                "retrieval_only" if query.mode == "retrieve" else "no_model_configured"
            )
            return Answer("not_generated", reason=reason)
        route = self.gateway.routes.get(alias)
        if route is None:
            raise ModelNotFoundError()
        # Privacy (checked before anything is sent; the gateway checks again on its own).
        if route.external and not await self.gateway.external_inference_enabled(principal):
            log.info("rag_external_inference_disabled", model_alias=alias)
            return Answer("not_generated", reason="external_inference_disabled")
        # An explicitly named quality model without the workspace opt-in is refused (403), never
        # replaced by the default: the caller asked for that model.
        if route.quality and not await self.gateway.quality_models_enabled(principal):
            log.info("rag_quality_model_refused", model_alias=alias)
            raise QualityModelsNotEnabledError()
        command = ChatCommand(
            model=alias,
            messages=build_messages(
                query.question, sources, profile=profile_for(route), history=query.history
            ),
            max_output_tokens=self.max_output_tokens,
            # Only routes that accept a temperature get one (others would refuse the request).
            temperature=self.temperature if route.temperature else None,
        )
        try:
            outcome = await self.gateway.chat(principal, command, request_id=request_id)
        except ExternalInferenceNotEnabledError:
            # Opt-in withdrawn between the two checks: still nothing was sent.
            return Answer("not_generated", reason="external_inference_disabled")
        parsed = parse_answer(outcome.result.content, sources)
        if parsed.insufficient:
            # G3.4: how the decline was recognised (marker, prose, empty); never the text.
            log.info("rag_answer_declined", declined_by=parsed.declined_by, model_alias=alias)
            return Answer("insufficient_evidence", text=parsed.text, outcome=outcome)
        checked = validate(parsed.text or "", sources, question=query.question)
        return Answer(
            "answered",
            text=parsed.text,
            outcome=outcome,
            unsupported_sentences=checked.unsupported,
        )
