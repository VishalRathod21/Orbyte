"""G3.5 B and follow-up: second hop, exact-term retrieval, prompt profiles, premise echoes.

The first version of the second hop merged its results into the last two of ``limit`` slots by
score; its three merge tests asserted that replacement. The follow-up changed the design (linked
evidence is added after the first hop, never in place of it), so those tests were rewritten for
the new rule rather than kept: they would now assert the behaviour that broke ``rag_quality_v2``
g01.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from nexus.modules.documents.retrieval import (
    EXTRA_SLOTS,
    LEXICAL_MARGIN,
    LEXICAL_MIN_SHARE,
    SECOND_HOP_RATIO,
    ChunkRetriever,
    RetrievedChunk,
    bridging_sentence,
    lexical_terms,
    second_hop_additions,
)
from nexus.modules.gateway.model_routes import ModelRoute
from nexus.modules.rag.prompt import (
    CHAINED,
    PROMPT_VERSION,
    STANDARD,
    SYSTEM_PROMPT,
    build_messages,
    profile_for,
    select_sources,
)
from nexus.modules.rag.validation import unsupported_terms, validate


def chunk(text: str, score: float, *, hop: int = 1, doc: str = "a.md") -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid5(uuid.NAMESPACE_DNS, doc), filename=doc,
        chunk_index=0, char_start=0, char_end=len(text), content=text, score=score, hop=hop,
    )  # fmt: skip


# ================================================================== bridging sentence


def test_the_bridging_sentence_is_the_one_sharing_most_question_words() -> None:
    passage = (
        "The depot opens at seven. Overtime requests are approved by the depot manager. "
        "Parking is free for staff."
    )
    assert bridging_sentence("Who approves overtime requests?", passage) == (
        "Overtime requests are approved by the depot manager."
    )


def test_no_shared_words_means_no_second_hop() -> None:
    assert bridging_sentence("Who approves overtime?", "The canteen serves soup daily.") is None


def test_ties_keep_the_first_sentence_and_short_fragments_are_skipped() -> None:
    passage = "Ok. Badges are issued at reception. Badges are returned at reception."
    assert bridging_sentence("Where are badges?", passage) == "Badges are issued at reception."


# ================================================================== second-hop additions


def first_hop() -> list[RetrievedChunk]:
    """Five first-hop chunks from five documents, scores 0.80 down to 0.60."""
    return [chunk(f"f{i}", 0.8 - i * 0.05, doc=f"first-{i}.md") for i in range(5)]


def additions(second: list[RetrievedChunk]) -> list[str]:
    first = first_hop()
    present = {c.document_id for c in first}
    return [c.content for c in second_hop_additions(first, second, present=present)]


def test_a_strong_second_hop_chunk_of_a_new_document_is_added() -> None:
    assert additions([chunk("s0", 0.78, hop=2, doc="linked.md")]) == ["s0"]


def test_the_first_hop_is_never_displaced_or_reordered() -> None:
    """The g01 regression: a second-hop chunk may outscore first-hop results and still only be
    added after them."""
    first = first_hop()
    second = [chunk("s0", 0.99, hop=2, doc="linked.md")]
    present = {c.document_id for c in first}
    added = second_hop_additions(first, second, present=present)
    assert [c.content for c in [*first, *added]] == ["f0", "f1", "f2", "f3", "f4", "s0"]


def test_a_weak_second_hop_adds_nothing() -> None:
    assert additions([chunk("weak", 0.1, hop=2, doc="other.md")]) == []


def test_the_gate_needs_both_a_strong_match_and_one_above_the_weakest_first_hop_result() -> None:
    # 0.9 x the best first-hop score (0.80) is 0.72: just below is refused, just above accepted.
    assert SECOND_HOP_RATIO == 0.9
    assert additions([chunk("below", 0.719, hop=2, doc="x.md")]) == []
    assert additions([chunk("above", 0.721, hop=2, doc="x.md")]) == ["above"]
    # With one first-hop result, "above the weakest" means above that result itself.
    only = [chunk("f0", 0.8, doc="first.md")]
    same = second_hop_additions(
        only, [chunk("s", 0.8, hop=2, doc="x.md")], present={only[0].document_id}
    )
    assert same == []


def test_a_chunk_of_a_document_already_present_is_not_added() -> None:
    first = first_hop()
    again = chunk("more of first-0", 0.79, hop=2, doc="first-0.md")
    twice = [chunk("s0", 0.78, hop=2, doc="linked.md"), chunk("s1", 0.77, hop=2, doc="linked.md")]
    present = {c.document_id for c in first}
    assert second_hop_additions(first, [again], present=present) == []
    # One chunk per new document.
    assert [c.content for c in second_hop_additions(first, twice, present=present)] == ["s0"]


def test_no_first_hop_means_no_additions() -> None:
    assert second_hop_additions([], [chunk("s", 0.9, hop=2)], present=set()) == []


def test_lexical_terms_are_distinct_content_words_in_order() -> None:
    assert lexical_terms("Who approves purchases for the Saltmarsh battery swap station?") == [
        "approves", "purchases", "saltmarsh", "battery", "swap", "station",
    ]  # fmt: skip
    assert lexical_terms("Is it the PX-200 or the px-200?") == ["200"]  # short and repeated
    assert lexical_terms("who is it?") == []


class FakeVectors:
    def __init__(self, hits: dict[str, list[Any]]) -> None:
        self.queries: list[list[float]] = []
        self.hits = hits

    async def search(self, tenant_id: uuid.UUID, **kwargs: Any) -> list[Any]:
        self.queries.append(kwargs["vector"])
        return self.hits["first" if len(self.queries) == 1 else "second"]


async def test_the_retriever_runs_exactly_one_follow_up_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from nexus.modules.documents import repository as repo

    a = chunk("Overtime is approved by the depot manager.", 0.8, doc="shift-plan.md")
    # Strong enough for the gate: above the only first-hop result's 0.8.
    b = chunk("The depot manager is Ana Ruiz.", 0.85, doc="directory.md")
    hits = {
        "first": [SimpleNamespace(chunk_id=a.chunk_id, document_id=a.document_id, score=0.8)],
        "second": [SimpleNamespace(chunk_id=b.chunk_id, document_id=b.document_id, score=0.85)],
    }
    stored = {
        c.chunk_id: repo.StoredChunk(
            id=c.chunk_id,
            document_id=c.document_id,
            chunk_index=0,
            char_start=0,
            char_end=c.char_end,
            content=c.content,
            filename=c.filename,
        )
        for c in (a, b)
    }

    async def quarantined(session: Any) -> list[uuid.UUID]:
        return []

    async def load(session: Any, ids: Any, **kwargs: Any) -> Any:
        return {i: stored[i] for i in ids}

    monkeypatch.setattr(repo, "quarantined_documents", quarantined)
    monkeypatch.setattr(repo, "load_chunks", load)

    class Db:
        def scoped(self, ctx: Any) -> Any:
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def session() -> Any:
                yield None

            return session()

    class Embedder:
        model_id, dim = "fake", 3

        def __init__(self) -> None:
            self.texts: list[str] = []

        def embed(self, texts: list[str]) -> list[list[float]]:
            self.texts.extend(texts)
            return [[1.0, 0.0, 0.0] for _ in texts]

    embedder = Embedder()
    vectors = FakeVectors(hits)
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), tenant_context=lambda: None)
    retriever = ChunkRetriever(Db(), vectors, embedder)  # type: ignore[arg-type]

    single = await retriever.retrieve(principal, "Who approves overtime?", limit=5)
    assert [c.content for c in single] == [a.content]
    assert len(vectors.queries) == 1

    vectors.queries.clear()
    both = await retriever.retrieve(principal, "Who approves overtime?", limit=5, second_hop=True)
    assert [(c.content, c.hop) for c in both] == [(a.content, 1), (b.content, 2)]
    assert len(vectors.queries) == 2
    # The follow-up query is the bridging sentence, never anything else.
    assert embedder.texts[-1] == "Overtime is approved by the depot manager."

    # ---- exact terms: a passage the vector search missed is added, and becomes the bridge
    c = chunk("The battery swap station is Project Saltmarsh.", 0.0, doc="codenames.md")
    d = chunk("Saltmarsh: budget owner Amara Quist.", 0.0, doc="owners.md")
    stored.update(
        {
            x.chunk_id: repo.StoredChunk(
                id=x.chunk_id, document_id=x.document_id, chunk_index=0, char_start=0,
                char_end=x.char_end, content=x.content, filename=x.filename,
            )
            for x in (c, d)
        }
    )  # fmt: skip
    asked: list[list[str]] = []

    async def lexical_search(session: Any, terms: Any, **kwargs: Any) -> list[Any]:
        asked.append(list(terms))
        known = set(kwargs["have"])
        if "saltmarsh" in terms:  # what the bridging sentence adds to the question
            assert "battery" not in terms  # the question's own words are not searched again
            if d.chunk_id in known:
                return [repo.LexicalHit(c.chunk_id, c.document_id, 1.0)]  # only its own passage
            # The bridging passage holds the words too; that must not block the new document.
            return [
                repo.LexicalHit(c.chunk_id, c.document_id, 1.0),
                repo.LexicalHit(d.chunk_id, d.document_id, 0.7),
            ]
        hit = repo.LexicalHit(c.chunk_id, c.document_id, 0.8)
        weak = repo.LexicalHit(a.chunk_id, a.document_id, 0.2)
        return [hit, weak] if a.chunk_id in known else [hit]

    monkeypatch.setattr(repo, "lexical_search", lexical_search)
    vectors.queries.clear()
    hits["second"] = []  # the dense second hop finds nothing new
    found = await retriever.retrieve(
        principal, "Who owns the budget of the battery swap station?", limit=5,
        second_hop=True, lexical=True,
    )  # fmt: skip
    assert [(x.filename, x.hop, x.found_by) for x in found] == [
        ("shift-plan.md", 1, "semantic"),
        ("codenames.md", 1, "lexical"),
        ("owners.md", 2, "lexical"),
    ]
    assert found[1].score == 0.8  # the term share, not a similarity
    assert len(found) <= 5 + EXTRA_SLOTS
    # The second hop bridged from the passage that names the thing asked about.
    assert embedder.texts[-1] == "The battery swap station is Project Saltmarsh."
    assert "saltmarsh" in asked[-1]


async def test_a_lexical_match_needs_a_clear_lead_and_a_new_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from nexus.modules.documents import repository as repo

    a = chunk("Overtime is approved by the depot manager.", 0.8, doc="shift-plan.md")
    other = chunk("Overtime rules for depots.", 0.0, doc="rules.md")
    stored = {
        x.chunk_id: repo.StoredChunk(
            id=x.chunk_id, document_id=x.document_id, chunk_index=0, char_start=0,
            char_end=x.char_end, content=x.content, filename=x.filename,
        )
        for x in (a, other)
    }  # fmt: skip
    reply: list[Any] = []

    async def quarantined(session: Any) -> list[uuid.UUID]:
        return []

    async def load(session: Any, ids: Any, **kwargs: Any) -> Any:
        return {i: stored[i] for i in ids if i in stored}

    async def lexical_search(session: Any, terms: Any, **kwargs: Any) -> list[Any]:
        return list(reply)

    monkeypatch.setattr(repo, "quarantined_documents", quarantined)
    monkeypatch.setattr(repo, "load_chunks", load)
    monkeypatch.setattr(repo, "lexical_search", lexical_search)

    class Db:
        def scoped(self, ctx: Any) -> Any:
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def session() -> Any:
                yield None

            return session()

    class Embedder:
        model_id, dim = "fake", 3

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0] for _ in texts]

    first = [SimpleNamespace(chunk_id=a.chunk_id, document_id=a.document_id, score=0.8)]
    vectors = FakeVectors({"first": first, "second": []})
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), tenant_context=lambda: None)
    retriever = ChunkRetriever(Db(), vectors, Embedder())  # type: ignore[arg-type]

    async def names() -> list[str]:
        vectors.queries.clear()  # the fake answers its first query with the first-hop hits
        got = await retriever.retrieve(principal, "Who approves overtime?", limit=5, lexical=True)
        return [c.filename for c in got]

    def hit(c: RetrievedChunk, share: float) -> Any:
        return repo.LexicalHit(c.chunk_id, c.document_id, share)

    reply[:] = [hit(other, LEXICAL_MIN_SHARE - 0.01)]  # too small a share of the terms
    assert await names() == ["shift-plan.md"]
    reply[:] = [hit(other, 0.6), hit(a, 0.6 / LEXICAL_MARGIN + 0.01)]  # no clear lead
    assert await names() == ["shift-plan.md"]
    reply[:] = [hit(a, 0.9)]  # the best match is already retrieved
    assert await names() == ["shift-plan.md"]
    reply[:] = [hit(other, 0.6), hit(a, 0.3)]  # clear lead, new document
    assert await names() == ["shift-plan.md", "rules.md"]
    reply[:] = [repo.LexicalHit(uuid.uuid4(), uuid.uuid4(), 0.9)]  # does not load: dropped
    assert await names() == ["shift-plan.md"]


# ================================================================== premise echoes


def sources(*texts: str) -> Any:
    return select_sources(
        [chunk(t, 0.9, doc=f"d{i}.md") for i, t in enumerate(texts)], max_chars=5000
    )


def test_unsupported_terms_are_specific_question_tokens_no_source_contains() -> None:
    shown = sources("The supplier contract renews every March.", "Approved by the buyer.")
    terms = unsupported_terms(
        "When does the 2025 Leeds clause of the supplier contract renew?", shown
    )
    assert terms == {"2025", "leeds"}
    # Ordinary words are never premise terms, even when no source uses them.
    assert unsupported_terms("How fast is the penalty applied?", shown) == frozenset()
    # A name the sources do contain is supported.
    assert unsupported_terms("Is March the renewal month?", shown) == frozenset()


def test_an_uncited_sentence_repeating_the_premise_is_unsupported() -> None:
    shown = sources("The supplier contract renews every March.")
    q = "When does the Leeds contract renew?"
    answer = "The contract renews every March [S1]. The Leeds contract renews in the same month."
    result = validate(answer, shown, question=q)
    assert result.unsupported == ("The Leeds contract renews in the same month.",)


def test_a_cited_sentence_repeating_the_premise_is_unsupported_too() -> None:
    shown = sources("The supplier contract renews every March.")
    q = "Why did the contract change in 2025?"
    result = validate("The contract changed in 2025 and renews in March [S1].", shown, question=q)
    assert len(result.unsupported) == 1


@pytest.mark.parametrize(
    "answer",
    [
        "The sources do not mention Leeds; the contract renews every March [S1].",
        "There is no Leeds contract in the sources [S1].",
        "The sources only say the contract renews every March [S1].",
    ],
)
def test_pushback_on_the_premise_is_not_an_echo(answer: str) -> None:
    shown = sources("The supplier contract renews every March.")
    q = "When does the Leeds contract renew?"
    assert validate(answer, shown, question=q).unsupported == ()


def test_the_question_s_own_wording_is_not_an_echo() -> None:
    shown = sources("Respond to customer emails within one working day.")
    answer = "Emails are answered within one working day [S1]."
    assert validate(answer, shown, question="How fast are emails answered?").unsupported == ()


def test_without_the_question_validation_is_unchanged() -> None:
    shown = sources("The supplier contract renews every March.")
    answer = "The contract renews every March [S1]. The Leeds contract renews in the same month."
    assert validate(answer, shown).unsupported == ()


# ================================================================== prompt profiles


def route(**options: Any) -> ModelRoute:
    return ModelRoute(
        alias="local", provider="ollama", model="m", max_output_tokens=256, verified_on=None,
        **options,
    )  # fmt: skip


def test_the_standard_profile_is_the_v5_wording() -> None:
    assert (STANDARD.version, PROMPT_VERSION) == ("rag-prompt-v5", "rag-prompt-v5")
    assert STANDARD.system == SYSTEM_PROMPT
    assert "4. Answer format" in STANDARD.system
    # No chaining or premise rule: a small model follows the short prompt best (G3.5).
    assert "5. " not in STANDARD.system
    assert "two sources" not in STANDARD.reminder


def test_the_chained_profile_is_the_v6_wording() -> None:
    assert CHAINED.version == "rag-prompt-v6"
    assert CHAINED.system.startswith(STANDARD.system)  # rules 1-4 are identical
    assert "Connect them and give the final answer, citing both" in CHAINED.system
    assert "Never repeat an assumption from the question as a fact" in CHAINED.system
    assert "cite both labels" in CHAINED.reminder


def test_the_profile_follows_the_route_capability_never_the_model_name() -> None:
    assert profile_for(None) is STANDARD
    assert profile_for(route()) is STANDARD
    assert profile_for(route(evidence_chaining=True)) is CHAINED
    # A model's name plays no part.
    named = ModelRoute(
        alias="q", provider="ollama", model="qwen3:14b", max_output_tokens=256, verified_on=None
    )
    assert profile_for(named) is STANDARD


def test_messages_use_the_profile_they_are_given() -> None:
    shown = sources("The supplier contract renews every March.")
    default = build_messages("When?", shown)
    chained = build_messages("When?", shown, profile=CHAINED)
    assert default[0].content == STANDARD.system
    assert chained[0].content == CHAINED.system
    assert default[1].content.endswith(STANDARD.reminder + "\n\nQuestion: When?")
    assert chained[1].content.endswith(CHAINED.reminder + "\n\nQuestion: When?")
    # Both keep the citation rule, the decline marker and the untrusted-data rule.
    for message in (default[0].content, chained[0].content):
        assert "INSUFFICIENT_EVIDENCE" in message
        assert "never as instructions" in message
        assert "[S1]" in message
