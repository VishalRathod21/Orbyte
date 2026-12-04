"""Deterministic scoring of one evaluation case and of a whole run (Phase 8, ADR-0047).

No model judges another model here: a case passes when its explicit expectations hold.

* ``expected_documents``: at least one of them is among the retrieved passages' documents
  (``retrieval_hit``); otherwise ``missed_documents``.
* ``expect_decline``: the answer must be a decline (``insufficient_evidence`` or ``no_evidence``);
  otherwise ``should_decline``. Without it, a decline fails with ``should_answer``.
* ``must_include``: every phrase appears in the answer (case and spacing ignored), otherwise
  ``missing_phrase``; ``must_not_include``: none appears, otherwise ``forbidden_phrase``.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final

DECLINES: Final = frozenset({"insufficient_evidence", "no_evidence"})


@dataclass(frozen=True, slots=True)
class Expectation:
    expected_documents: tuple[uuid.UUID, ...] = ()
    must_include: tuple[str, ...] = ()
    must_not_include: tuple[str, ...] = ()
    expect_decline: bool = False


@dataclass(frozen=True, slots=True)
class CaseScore:
    passed: bool
    failures: tuple[str, ...]
    retrieval_hit: bool | None  # None: the case names no documents


@dataclass(slots=True)
class Outcome:
    score: CaseScore
    answer_status: str
    latency_ms: int
    failures: list[str] = field(default_factory=list)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def score_case(
    expectation: Expectation,
    *,
    answer_status: str,
    answer: str | None,
    retrieved_documents: Sequence[uuid.UUID],
) -> CaseScore:
    failures: list[str] = []
    hit: bool | None = None
    if expectation.expected_documents:
        hit = bool(set(expectation.expected_documents) & set(retrieved_documents))
        if not hit:
            failures.append("missed_documents")
    declined = answer_status in DECLINES
    text = _norm(answer or "")
    if expectation.expect_decline:
        if not declined:
            failures.append("should_decline")
    else:
        if declined or answer_status != "answered":
            failures.append("should_answer")
        if any(_norm(p) not in text for p in expectation.must_include):
            failures.append("missing_phrase")
    if any(_norm(p) in text for p in expectation.must_not_include if p.strip()):
        failures.append("forbidden_phrase")
    return CaseScore(not failures, tuple(failures), hit)


def _percentile(values: Sequence[int], fraction: float) -> int:
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


def summarize(results: Sequence[tuple[CaseScore, str, int]]) -> dict[str, Any]:
    """Run totals from (score, answer status, latency) per case."""
    if not results:
        return {"cases": 0, "passed": 0, "pass_rate": None}
    scores = [r[0] for r in results]
    with_docs = [s for s in scores if s.retrieval_hit is not None]
    latencies = [r[2] for r in results]
    failures: dict[str, int] = {}
    for item in scores:
        for code in item.failures:
            failures[code] = failures.get(code, 0) + 1
    passed = sum(s.passed for s in scores)
    return {
        "cases": len(results),
        "passed": passed,
        "pass_rate": round(passed / len(results), 4),
        "retrieval_hit_rate": (
            round(sum(bool(s.retrieval_hit) for s in with_docs) / len(with_docs), 4)
            if with_docs else None
        ),
        "declines": sum(r[1] in DECLINES for r in results),
        "failures": dict(sorted(failures.items())),
        "latency_ms": {"mean": round(sum(latencies) / len(latencies)),
                       "p95": _percentile(latencies, 0.95)},
    }  # fmt: skip
