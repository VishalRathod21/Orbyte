"""Evaluation scoring (Phase 8): deterministic expectations per case and run summaries."""

from __future__ import annotations

import uuid

from nexus.modules.evaluations.scoring import Expectation, score_case, summarize

DOC_A, DOC_B = uuid.uuid4(), uuid.uuid4()


def test_a_correct_cited_answer_passes() -> None:
    result = score_case(
        Expectation(expected_documents=(DOC_A,), must_include=("ninth of  March",)),
        answer_status="answered", answer="The launch moves to the Ninth of March [S1].",
        retrieved_documents=[DOC_B, DOC_A],
    )  # fmt: skip
    assert (result.passed, result.failures, result.retrieval_hit) == (True, (), True)


def test_each_expectation_has_its_own_failure() -> None:
    result = score_case(
        Expectation(expected_documents=(DOC_A,), must_include=("March",),
                    must_not_include=("cancelled",)),
        answer_status="answered", answer="The launch is cancelled.", retrieved_documents=[DOC_B],
    )  # fmt: skip
    assert result.failures == ("missed_documents", "missing_phrase", "forbidden_phrase")
    assert result.retrieval_hit is False


def test_declines() -> None:
    expect = Expectation(expect_decline=True)
    assert score_case(expect, answer_status="insufficient_evidence", answer=None,
                      retrieved_documents=[]).passed  # fmt: skip
    assert score_case(expect, answer_status="answered", answer="Yes.",
                      retrieved_documents=[]).failures == ("should_decline",)  # fmt: skip
    assert score_case(Expectation(), answer_status="no_evidence", answer=None,
                      retrieved_documents=[]).failures == ("should_answer",)  # fmt: skip


def test_summary() -> None:
    good = score_case(Expectation(expected_documents=(DOC_A,)), answer_status="answered",
                      answer="x", retrieved_documents=[DOC_A])  # fmt: skip
    bad = score_case(Expectation(expected_documents=(DOC_A,)), answer_status="no_evidence",
                     answer=None, retrieved_documents=[])  # fmt: skip
    plain = score_case(Expectation(), answer_status="answered", answer="x", retrieved_documents=[])
    summary = summarize(
        [(good, "answered", 100), (bad, "no_evidence", 300), (plain, "answered", 200)]
    )
    assert summary["cases"] == 3
    assert summary["passed"] == 2
    assert summary["pass_rate"] == 0.6667
    assert summary["retrieval_hit_rate"] == 0.5  # only cases that name documents
    assert summary["declines"] == 1
    assert summary["failures"] == {"missed_documents": 1, "should_answer": 1}
    assert summary["latency_ms"] == {"mean": 200, "p95": 300}
    assert summarize([]) == {"cases": 0, "passed": 0, "pass_rate": None}
