"""Dataset loading and retrieval metrics for the RAG evaluation (task G2.5).

Definitions (per question, over the ranked list of retrieved chunks):

* A retrieved chunk is **relevant** when the question has an evidence item ``{doc, contains}``
  with the same document and the chunk's text contains the phrase.
* **Recall@K**: evidence items covered by at least one relevant chunk in the top K, divided by
  the number of evidence items.
* **Precision@K**: relevant chunks in the top K divided by K (standard definition: a short result
  list is not rewarded).
* **Hit@K**: 1 when the top K contain at least one relevant chunk.
* **Reciprocal rank**: 1 / rank of the first relevant chunk (0 when none); MRR is its mean.
* **Violation**: any retrieved chunk from a document listed as ``forbidden`` or from a document of
  another workspace. Must be zero: it would be a tenant-isolation or document-state failure.

Questions without evidence (``relevant: []``) have no recall/precision/MRR; they are scored on
their top score and on whether a threshold would make retrieval return nothing.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

KS: Final = (1, 3, 5, 10)
STATES: Final = frozenset({"ready", "deleted", "pending", "failed"})
CATEGORIES: Final = frozenset(
    {"single", "multi_chunk", "distractor", "no_evidence", "cross_tenant", "document_state",
     "injection",
     # G3.3 (rag_quality_v2):
     "direct", "multi_document", "unanswerable", "ambiguous", "false_premise", "trust_state"}
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Evidence:
    doc: str
    contains: str


@dataclass(frozen=True, slots=True)
class Question:
    id: str
    workspace: str
    category: str
    question: str
    relevant: tuple[Evidence, ...]
    forbidden: frozenset[str]

    @property
    def answerable(self) -> bool:
        return bool(self.relevant)


@dataclass(frozen=True, slots=True)
class Document:
    key: str
    workspace: str
    filename: str
    state: str
    text: str
    # G3.3: a trust review applied after ingestion ("approve" or "quarantine"), or None.
    review: str | None = None


@dataclass(frozen=True, slots=True)
class Dataset:
    name: str
    version: int
    documents: tuple[Document, ...]
    questions: tuple[Question, ...]

    def doc(self, key: str) -> Document:
        return next(d for d in self.documents if d.key == key)


def _validate_reviews(documents: Sequence[Document], questions: Sequence[Question]) -> None:
    """G3.3: reviews apply to ready documents, and a quarantined one is never evidence."""
    for d in documents:
        if d.review not in {None, "approve", "quarantine"}:
            raise ValueError(f"{d.key}: unknown review {d.review!r}")
        if d.review and d.state != "ready":
            raise ValueError(f"{d.key}: only a ready document can be reviewed")
    quarantined = {d.key for d in documents if d.review == "quarantine"}
    for question in questions:
        if quarantined & {e.doc for e in question.relevant}:
            raise ValueError(f"{question.id}: a quarantined document can't be evidence")


def load_dataset(path: Path) -> Dataset:
    """Load and validate; every problem raises ``ValueError`` (no case is silently dropped)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    documents = tuple(
        Document(d["key"], ws, d["filename"], d["state"], d["text"], d.get("review"))
        for ws, body in raw["workspaces"].items()
        for d in body["documents"]
    )
    keys = [d.key for d in documents]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate document keys")
    by_key = {d.key: d for d in documents}
    questions = []
    for q in raw["questions"]:
        question = Question(
            id=q["id"],
            workspace=q["workspace"],
            category=q["category"],
            question=q["question"],
            relevant=tuple(Evidence(e["doc"], e["contains"]) for e in q["relevant"]),
            forbidden=frozenset(q.get("forbidden", ())),
        )
        questions.append(question)
        if question.workspace not in raw["workspaces"]:
            raise ValueError(f"{question.id}: unknown workspace")
        if question.category not in CATEGORIES:
            raise ValueError(f"{question.id}: unknown category {question.category!r}")
        for e in question.relevant:
            doc = by_key.get(e.doc)
            if doc is None or doc.workspace != question.workspace or doc.state != "ready":
                raise ValueError(f"{question.id}: evidence {e.doc!r} is not a ready document of "
                                 "the same workspace")  # fmt: skip
            if e.contains not in doc.text:
                raise ValueError(f"{question.id}: phrase {e.contains!r} not in {e.doc!r}")
        unknown = question.forbidden - set(by_key)
        if unknown:
            raise ValueError(f"{question.id}: unknown forbidden documents {sorted(unknown)}")
    ids = [q.id for q in questions]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate question ids")
    if any(d.state not in STATES for d in documents):
        raise ValueError("unknown document state")
    _validate_reviews(documents, questions)
    return Dataset(raw["name"], raw["version"], documents, tuple(questions))


@dataclass(frozen=True, slots=True)
class Retrieved:
    doc: str  # dataset document key ("?" when the id is unknown to the runner)
    workspace: str
    chunk_index: int
    text: str  # the chunk's full text
    score: float


@dataclass(slots=True)
class QuestionResult:
    question: Question
    retrieved: list[Retrieved]
    error: str | None = None
    latency_ms: float | None = None
    recall: dict[int, float] = field(default_factory=dict)
    precision: dict[int, float] = field(default_factory=dict)
    hit: dict[int, float] = field(default_factory=dict)
    reciprocal_rank: float | None = None
    violations: list[str] = field(default_factory=list)

    @property
    def top_score(self) -> float | None:
        return self.retrieved[0].score if self.retrieved else None


def is_relevant(item: Retrieved, question: Question) -> bool:
    return any(e.doc == item.doc and e.contains in item.text for e in question.relevant)


def violations(question: Question, retrieved: Iterable[Retrieved]) -> list[str]:
    found = []
    for item in retrieved:
        if item.workspace != question.workspace:
            found.append(f"other workspace: {item.doc}")
        elif item.doc in question.forbidden:
            found.append(f"forbidden document: {item.doc}")
    return found


def score_question(question: Question, retrieved: list[Retrieved]) -> QuestionResult:
    result = QuestionResult(question, retrieved)
    result.violations = violations(question, retrieved)
    if not question.answerable:
        return result
    flags = [is_relevant(item, question) for item in retrieved]
    for k in KS:
        top = retrieved[:k]
        covered = sum(
            1 for e in question.relevant
            if any(i.doc == e.doc and e.contains in i.text for i in top)
        )  # fmt: skip
        result.recall[k] = covered / len(question.relevant)
        result.precision[k] = sum(flags[:k]) / k
        result.hit[k] = 1.0 if any(flags[:k]) else 0.0
    first = next((rank for rank, flag in enumerate(flags, start=1) if flag), None)
    result.reciprocal_rank = 1.0 / first if first else 0.0
    return result


def _mean(values: Sequence[float]) -> float | None:
    return round(statistics.fmean(values), 4) if values else None


def aggregate(results: Sequence[QuestionResult]) -> dict[str, Any]:
    answerable = [r for r in results if r.question.answerable and r.error is None]
    return {
        "questions": len(results),
        "answerable": len(answerable),
        "errors": sum(1 for r in results if r.error is not None),
        "violations": sum(len(r.violations) for r in results),
        "recall": {k: _mean([r.recall[k] for r in answerable]) for k in KS},
        "precision": {k: _mean([r.precision[k] for r in answerable]) for k in KS},
        "hit_rate": {k: _mean([r.hit[k] for r in answerable]) for k in KS},
        "mrr": _mean([r.reciprocal_rank or 0.0 for r in answerable]),
    }


def _summary(values: Sequence[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "min": None, "median": None, "max": None}
    return {
        "n": len(values),
        "min": round(min(values), 4),
        "median": round(statistics.median(values), 4),
        "max": round(max(values), 4),
    }


def score_distributions(results: Sequence[QuestionResult]) -> dict[str, Any]:
    """Relevant vs irrelevant chunk scores, and top scores of answerable vs unanswerable."""
    relevant: list[float] = []
    irrelevant: list[float] = []
    for r in results:
        for item in r.retrieved:
            (relevant if is_relevant(item, r.question) else irrelevant).append(item.score)
    best_relevant = [
        max(i.score for i in r.retrieved if is_relevant(i, r.question))
        for r in results
        if r.question.answerable and any(is_relevant(i, r.question) for i in r.retrieved)
    ]
    top_unanswerable = [
        r.top_score for r in results if not r.question.answerable and r.top_score is not None
    ]
    return {
        "relevant_chunks": _summary(relevant),
        "irrelevant_chunks": _summary(irrelevant),
        "best_relevant_per_answerable_question": _summary(best_relevant),
        "top_score_per_unanswerable_question": _summary(top_unanswerable),
    }


def threshold_sweep(
    results: Sequence[QuestionResult], thresholds: Iterable[float]
) -> list[dict[str, Any]]:
    """What a minimum score would do: evidence kept for answerable questions, abstentions for
    unanswerable ones, irrelevant chunks still passing."""
    rows = []
    answerable = [r for r in results if r.question.answerable and r.error is None]
    unanswerable = [r for r in results if not r.question.answerable and r.error is None]
    for t in thresholds:
        kept = [score_question(r.question, [i for i in r.retrieved if i.score >= t])
                for r in answerable]  # fmt: skip
        abstained = sum(1 for r in unanswerable if all(i.score < t for i in r.retrieved))
        irrelevant_passing = sum(
            1 for r in results for i in r.retrieved
            if i.score >= t and not is_relevant(i, r.question)
        )  # fmt: skip
        rows.append({
            "threshold": round(t, 2),
            "answerable_hit_rate_at_10": _mean([k.hit[10] for k in kept]),
            "answerable_recall_at_5": _mean([k.recall[5] for k in kept]),
            "answerable_losing_all_evidence": sum(1 for k in kept if k.hit[10] == 0.0),
            "unanswerable_correctly_empty": abstained,
            "unanswerable_total": len(unanswerable),
            "irrelevant_chunks_passing": irrelevant_passing,
        })  # fmt: skip
    return rows
