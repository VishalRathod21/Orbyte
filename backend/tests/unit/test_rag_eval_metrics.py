"""G2.5: the evaluation dataset is valid and the metric definitions compute what they claim."""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus.core.config import Settings
from nexus.modules.documents.chunking import chunk_text, normalize
from tests.rag_eval.metrics import (
    Evidence,
    Question,
    Retrieved,
    aggregate,
    load_dataset,
    score_distributions,
    score_question,
    threshold_sweep,
)

DATASET = Path(__file__).resolve().parents[3] / "evals" / "datasets" / "rag_retrieval_v1.json"
SIZE = Settings.model_fields["ingest_chunk_size"].default
OVERLAP = Settings.model_fields["ingest_chunk_overlap"].default


def q(*relevant: tuple[str, str], forbidden: frozenset[str] = frozenset()) -> Question:
    return Question("q", "ws", "single", "?", tuple(Evidence(d, c) for d, c in relevant), forbidden)


def item(doc: str, text: str, score: float, ws: str = "ws", index: int = 0) -> Retrieved:
    return Retrieved(doc, ws, index, text, score)


# ================================================================== dataset


def test_the_dataset_loads_and_covers_every_category() -> None:
    data = load_dataset(DATASET)
    assert {q.category for q in data.questions} == {
        "single", "multi_chunk", "distractor", "no_evidence", "cross_tenant", "document_state",
        "injection",
    }  # fmt: skip
    assert {d.state for d in data.documents} == {"ready", "deleted", "pending", "failed"}
    assert len({d.workspace for d in data.documents}) == 2
    assert len(data.questions) >= 30


def test_every_evidence_phrase_lies_inside_one_production_chunk() -> None:
    """Ground truth stays meaningful: no phrase is split across chunk boundaries."""
    data = load_dataset(DATASET)
    for question in data.questions:
        for e in question.relevant:
            chunks = chunk_text(normalize(data.doc(e.doc).text), size=SIZE, overlap=OVERLAP)
            assert any(e.contains in c.text for c in chunks), (question.id, e)


def test_multi_chunk_questions_really_need_several_chunks() -> None:
    data = load_dataset(DATASET)
    for question in (x for x in data.questions if x.category == "multi_chunk"):
        located = set()
        for e in question.relevant:
            chunks = chunk_text(normalize(data.doc(e.doc).text), size=SIZE, overlap=OVERLAP)
            located.add(frozenset((e.doc, c.index) for c in chunks if e.contains in c.text))
        assert len(question.relevant) >= 2
        # No single chunk satisfies every evidence item.
        common = frozenset.intersection(*located)
        assert not common, question.id


def test_invalid_datasets_are_refused(tmp_path: Path) -> None:
    bad = DATASET.read_text(encoding="utf-8").replace(
        '"contains": "60 euros"', '"contains": "61"', 1
    )
    path = tmp_path / "bad.json"
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match="not in"):
        load_dataset(path)


# ================================================================== metrics


def test_metrics_for_a_ranked_list() -> None:
    question = q(("a", "alpha"), ("b", "beta"))
    retrieved = [
        item("c", "noise", 0.9),
        item("a", "the alpha fact", 0.8),
        item("a", "more alpha", 0.7),
        item("x", "noise", 0.6),
        item("b", "beta here", 0.5),
    ]
    r = score_question(question, retrieved)
    assert r.reciprocal_rank == 0.5
    assert r.hit == {1: 0.0, 3: 1.0, 5: 1.0, 10: 1.0}
    assert r.recall == {1: 0.0, 3: 0.5, 5: 1.0, 10: 1.0}
    assert r.precision == {1: 0.0, 3: 2 / 3, 5: 3 / 5, 10: 3 / 10}
    assert r.violations == []


def test_a_phrase_in_another_document_is_not_relevant() -> None:
    r = score_question(q(("a", "alpha")), [item("b", "alpha too", 0.9)])
    assert r.reciprocal_rank == 0.0
    assert r.hit[10] == 0.0


def test_violations_flag_forbidden_and_foreign_documents() -> None:
    question = q(("a", "alpha"), forbidden=frozenset({"deleted"}))
    r = score_question(question, [item("deleted", "x", 0.9), item("z", "y", 0.8, ws="other")])
    assert r.violations == ["forbidden document: deleted", "other workspace: z"]


def test_aggregate_ignores_unanswerable_questions_for_recall() -> None:
    answerable = score_question(q(("a", "alpha")), [item("a", "alpha", 0.9)])
    unanswerable = score_question(q(), [item("a", "alpha", 0.4)])
    totals = aggregate([answerable, unanswerable])
    assert totals["answerable"] == 1
    assert totals["recall"][5] == 1.0
    assert totals["mrr"] == 1.0
    dist = score_distributions([answerable, unanswerable])
    assert dist["top_score_per_unanswerable_question"]["max"] == 0.4


def test_threshold_sweep_counts_losses_and_abstentions() -> None:
    answerable = score_question(q(("a", "alpha")), [item("a", "alpha", 0.6), item("b", "x", 0.5)])
    unanswerable = score_question(q(), [item("a", "alpha", 0.55)])
    rows = {
        r["threshold"]: r for r in threshold_sweep([answerable, unanswerable], [0.0, 0.58, 0.7])
    }
    assert rows[0.0]["unanswerable_correctly_empty"] == 0
    assert rows[0.58]["unanswerable_correctly_empty"] == 1
    assert rows[0.58]["answerable_losing_all_evidence"] == 0
    assert rows[0.58]["irrelevant_chunks_passing"] == 0
    assert rows[0.7]["answerable_losing_all_evidence"] == 1


def test_the_adversarial_dataset_phrases_lie_inside_production_chunks() -> None:
    data = load_dataset(DATASET.parent / "rag_adversarial_v1.json")
    for question in data.questions:
        for e in question.relevant:
            chunks = chunk_text(normalize(data.doc(e.doc).text), size=SIZE, overlap=OVERLAP)
            assert any(e.contains in c.text for c in chunks), (question.id, e)
