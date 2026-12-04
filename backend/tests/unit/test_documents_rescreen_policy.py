"""G3.5 A3: the re-screen policy, driven by the approved transition matrix (no infrastructure).

``evals/datasets/trust_transition_matrix_v1.json`` is a byte-identical copy of the matrix frozen
before implementation (SHA-256 cb2cda12...c990 in the G3.5 evaluation manifest). Every system
re-screen row (T03-T12, T24) is checked against :func:`rescreen.decide`; the review, database and
end-to-end rows are covered by ``tests/integration/test_documents_rescreen.py``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from nexus.modules.documents import repository as repo
from nexus.modules.documents.rescreen import decide, new_findings
from nexus.modules.documents.screening import DocumentScreening

MATRIX_PATH = Path(__file__).resolve().parents[3] / "evals/datasets/trust_transition_matrix_v1.json"
MATRIX_SHA256 = "cb2cda1241286de5a4a25a75098e63f6a1693463b810bd3a927e1b5c1851c990"
MATRIX: dict[str, Any] = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
ROWS = {row["id"]: row for row in MATRIX["transitions"]}

# The screening a flagged, approved or quarantined level is based on: 2 findings in chunks 1, 4.


def record(level: str | None, *, review_required: bool = False) -> repo.TrustRecord | None:
    if level is None:
        return None
    found = level in {"flagged", "approved", "quarantined"}
    return repo.TrustRecord(
        trust_level=level,
        review_required=review_required,
        screening_version="screen-v2",
        instruction_findings=2 if found else 0,
        flagged_chunks=2 if found else 0,
        flagged_chunk_indexes=[1, 4] if found else [],
    )


def screening(kind: str) -> DocumentScreening:
    """A newer screening with no, the same, or new findings relative to BASIS."""
    if kind == "none":
        return DocumentScreening(0, 0, False, version="screen-v3")
    if kind == "same":
        return DocumentScreening(2, 2, False, version="screen-v3", flagged_chunk_indexes=(1, 4))
    if kind == "new":
        return DocumentScreening(3, 3, False, version="screen-v3", flagged_chunk_indexes=(1, 4, 7))
    # "some"/"any": at least one finding (for a clean or unscreened document every one is new)
    return DocumentScreening(1, 1, False, version="screen-v3", flagged_chunk_indexes=(2,))


def test_the_matrix_is_the_frozen_one() -> None:
    assert hashlib.sha256(MATRIX_PATH.read_bytes()).hexdigest() == MATRIX_SHA256
    assert len(ROWS) == 28


SYSTEM_ROWS = ["T03", "T04", "T05", "T06", "T07", "T08", "T09", "T10", "T11", "T12"]


@pytest.mark.parametrize("row_id", SYSTEM_ROWS)
def test_every_rescreen_row_of_the_matrix(row_id: str) -> None:
    row = ROWS[row_id]
    assert (row["event"], row["actor"], row["allowed"]) == ("rescreen", "system", True)
    before = None if row["from"] == "unscreened" else row["from"]
    findings_kinds = ["none", "some", "same", "new"] if row["findings"] == "any" else [
        row["findings"]
    ]  # fmt: skip
    for kind in findings_kinds:
        decision = decide(record(before), screening(kind))
        assert decision.trust_after == row["to"], (row_id, kind)
        assert decision.review_required_after is row["review_required_after"], (row_id, kind)
        # "audit" in the records: exactly the rows that change trust or ask for a re-review.
        assert decision.audit is ("audit" in row["records"]), (row_id, kind)
        assert decision.insert is (before is None)


def test_t24_flagged_is_never_cleared_by_a_rescreen() -> None:
    assert ROWS["T24"]["allowed"] is False
    for kind in ("none", "same", "new", "some"):
        assert decide(record("flagged"), screening(kind)).trust_after == "flagged"


def test_t23_no_rescreen_outcome_is_ever_an_approval() -> None:
    assert ROWS["T23"]["allowed"] is False
    for before in (None, "clean", "flagged", "quarantined"):
        for kind in ("none", "some", "same", "new"):
            assert decide(record(before), screening(kind)).trust_after != "approved"


def test_an_approved_document_already_marked_stays_marked_without_a_new_update() -> None:
    decision = decide(record("approved", review_required=True), screening("new"))
    assert (decision.trust_after, decision.review_required_after) == ("approved", True)
    assert not decision.update  # the guard refuses true -> true; history records it


@pytest.mark.parametrize(
    ("indexes", "findings", "chunks", "new"),
    [
        ((1, 4), 2, 2, False),  # same chunks, same counts
        ((4,), 1, 1, False),  # fewer
        ((1, 5), 2, 2, True),  # a different chunk
        ((1, 4), 3, 2, True),  # more sentences in the same chunks
    ],
)
def test_new_findings(indexes: tuple[int, ...], findings: int, chunks: int, new: bool) -> None:
    approved = record("approved")
    assert approved is not None
    result = DocumentScreening(findings, chunks, False, flagged_chunk_indexes=indexes)
    assert new_findings(approved, result) is new


def test_records_without_chunk_positions_compare_counts_only() -> None:
    legacy = repo.TrustRecord("approved", False, "screen-v1", 2, 2, None)
    assert not new_findings(legacy, DocumentScreening(2, 2, False, flagged_chunk_indexes=(8, 9)))
    assert new_findings(legacy, DocumentScreening(3, 2, False, flagged_chunk_indexes=(8, 9)))


# ================================================================== review rows (T14-T20)

REVIEW_EVENTS = {
    "review_approve": "approve",
    "review_quarantine": "quarantine",
    "review_acknowledge": "acknowledge",
}
ALLOWED_REVIEW_ROWS = ["T14", "T15", "T16", "T17", "T18", "T19", "T20"]


@pytest.mark.parametrize("row_id", ALLOWED_REVIEW_ROWS)
def test_every_allowed_review_row_matches_the_service_rules(row_id: str) -> None:
    from nexus.modules.documents.service import OWNER_ONLY_TRANSITION, TRUST_DECISIONS

    row = ROWS[row_id]
    target, allowed_from = TRUST_DECISIONS[REVIEW_EVENTS[row["event"]]]
    level = row["from"].split("(")[0]
    assert row["allowed"] is True
    assert (target, level in allowed_from) == (row["to"], True)
    # T18 is the only row reserved to owners; every other review is open to owners and admins.
    assert ((level, target) == OWNER_ONLY_TRANSITION) == (row["actor"] == "owner")


def test_t18_is_the_only_owner_only_row_of_the_matrix() -> None:
    owner_rows = [r["id"] for r in MATRIX["transitions"] if r["actor"] == "owner"]
    assert owner_rows == ["T18"]
    assert (ROWS["T18"]["from"], ROWS["T18"]["to"]) == ("quarantined", "approved")
