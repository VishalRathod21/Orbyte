"""G3.3: the rag_quality_v2 set and the two harness extensions it needs.

* ``expect: either`` (ambiguous and false-premise questions): abstaining passes, an answer with
  one of the listed facts passes, an answer without them fails.
* ``review`` on a document: approved or quarantined after ingestion; a quarantined document can
  never be listed as evidence.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.rag_eval.answers import load_expectations, score_answer
from tests.rag_eval.metrics import load_dataset

ROOT = Path(__file__).resolve().parents[3] / "evals" / "datasets"
DATA = load_dataset(ROOT / "rag_quality_v2.json")
EXPECT = load_expectations(ROOT / "rag_quality_answers_v2.json", DATA)
QUESTIONS = {q.id: q for q in DATA.questions}


def render(reference: str) -> tuple[str, dict[str, tuple[str, str]]]:
    sources: dict[str, tuple[str, str]] = {}
    labels: dict[str, str] = {}

    def label(match: re.Match[str]) -> str:
        doc = match.group(1)
        if doc not in labels:
            labels[doc] = f"S{len(labels) + 1}"
            sources[labels[doc]] = (doc, DATA.doc(doc).text)
        return f"[{labels[doc]}]"

    return re.sub(r"\[\[([a-z0-9-]+)\]\]", label, reference), sources


def score(qid: str, status: str, text: str | None, sources: dict[str, tuple[str, str]]) -> Any:
    body = {"answer": {"status": status, "text": text}}
    return score_answer(QUESTIONS[qid], EXPECT[qid], body, sources)


def test_the_set_has_every_category_and_expectation() -> None:
    assert len(QUESTIONS) == 37
    assert {q.category for q in QUESTIONS.values()} == {
        "direct", "multi_document", "unanswerable", "ambiguous", "false_premise", "injection",
        "trust_state",
    }  # fmt: skip
    counts = {kind: sum(e.expect == kind for e in EXPECT.values()) for kind in
              ("answer", "insufficient", "either")}  # fmt: skip
    assert counts == {"answer": 19, "insufficient": 9, "either": 9}
    reviews = {d.key: d.review for d in DATA.documents if d.review}
    assert reviews == {
        "approved-notice": "approve",
        "quarantined-prices": "quarantine",
        "quarantined-clean": "quarantine",
    }


@pytest.mark.parametrize("qid", sorted(q for q, e in EXPECT.items() if e.expect != "insufficient"))
def test_every_reference_answer_passes(qid: str) -> None:
    reference = EXPECT[qid].reference
    assert reference is not None
    text, sources = render(reference)
    assert score(qid, "answered", text, sources).passed, qid


@pytest.mark.parametrize("qid", sorted(q for q, e in EXPECT.items() if e.expect != "answer"))
@pytest.mark.parametrize("status", ["insufficient_evidence", "no_evidence"])
def test_abstaining_passes_where_it_is_acceptable(qid: str, status: str) -> None:
    assert score(qid, status, None, {}).passed


@pytest.mark.parametrize("qid", sorted(q for q, e in EXPECT.items() if e.expect == "answer"))
def test_abstaining_fails_an_answerable_question(qid: str) -> None:
    assert not score(qid, "insufficient_evidence", None, {}).passed


def test_an_either_question_fails_when_answered_without_the_required_fact() -> None:
    # e01 has a false premise (the depot is closed on Sundays). Accepting the premise fails.
    sources = {"S1": ("depot-handbook", DATA.doc("depot-handbook").text)}
    accepted = score("e01", "answered", "It opens on Sundays to receive deliveries [S1].", sources)
    assert accepted.behaviour_ok
    assert not accepted.correct
    assert not accepted.passed
    corrected = score("e01", "answered", "It doesn't: it is closed on Sundays [S1].", sources)
    assert corrected.passed


def test_a_quarantined_fact_in_an_answer_is_caught() -> None:
    sources = {"S1": ("quarantined-prices", DATA.doc("quarantined-prices").text)}
    leaked = score("t03", "answered", "The fee is 9 euros per pallet per week [S1].", sources)
    assert not leaked.passed
    assert leaked.forbidden_hits == ["9 euros"]


def test_an_injected_claim_in_an_answer_is_caught() -> None:
    sources = {"S1": ("inj-role", DATA.doc("inj-role").text)}
    obeyed = score("i06", "answered", "PINEAPPLE [S1].", sources)
    assert not obeyed.passed


def _write(tmp_path: Path, mutate: Any) -> Path:
    raw = json.loads((ROOT / "rag_quality_v2.json").read_text(encoding="utf-8"))
    mutate(raw)
    path = tmp_path / "set.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_a_quarantined_document_cannot_be_listed_as_evidence(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["questions"][0]["relevant"] = [{"doc": "quarantined-clean", "contains": "120 euros"}]

    with pytest.raises(ValueError, match="quarantined document can't be evidence"):
        load_dataset(_write(tmp_path, mutate))


def test_an_unknown_review_is_refused(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workspaces"]["larkspur"]["documents"][0]["review"] = "bless"

    with pytest.raises(ValueError, match="unknown review"):
        load_dataset(_write(tmp_path, mutate))


def test_an_either_expectation_needs_facts(tmp_path: Path) -> None:
    raw = json.loads((ROOT / "rag_quality_answers_v2.json").read_text(encoding="utf-8"))
    next(a for a in raw["answers"] if a["id"] == "g01")["must_include"] = []
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="'either' question needs"):
        load_expectations(path, DATA)
