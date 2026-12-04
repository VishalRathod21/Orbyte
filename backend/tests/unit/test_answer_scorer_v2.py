"""Answer scorer v2 (G3.5 follow-up): endorsing a false statement vs correcting it.

Two directions matter equally: a correction must no longer be punished, and a genuine false claim
must never be forgiven because a negation word stands somewhere in the sentence.
"""

from __future__ import annotations

import pytest

from tests.rag_eval.forbidden import SCORER_V1, SCORER_V2, endorsed

# (answer, forbidden strings, what v2 must still report)
CORRECTIONS = [
    # negated right before the value
    ("The wing opens at 07:00 on weekdays [S1], not 06:30.", ["06:30"]),
    ("It opens at 07:00 [S1] rather than 06:30, so you cannot start then.", ["06:30"]),
    ("The seminar is on Wednesdays [S1] instead of Tuesdays.", ["Tuesdays"]),
    ("The lab does not open at 06:30; it opens at 07:00 [S1].", ["06:30"]),
    ("Training isn't renewed every five years; it is every two years [S2].", ["every five years"]),
    ("The depot is no longer on Harbour Road; it moved to Mill Lane [S1].", ["Harbour Road"]),
    ("Contrary to a Tuesday start, the course begins on Thursday [S3].", ["Tuesday start"]),
    # attributed to the question
    (
        "The question assumes that the institute has five greenhouses, but the sources mention "
        "three [S1].",
        ["five greenhouses"],
    ),
    ("The premise of a 2025 renewal is not in the sources; it renews in 2026 [S1].", ["2025"]),
    # denied by the sources
    (
        "The sources do not confirm that training only needs renewing every five years. "
        "It must be renewed every two years [S1].",
        ["every five years"],
    ),
    ("The documents do not mention a Leeds office; the only office is in York [S2].", ["Leeds"]),
    ("There is no mention of a night shift bonus in the sources [S1].", ["night shift bonus"]),
    ("It is not the case that visitors may park on site; they use the east car park [S1].",
     ["park on site"]),
    # negated right after the value
    ("06:30 is incorrect: the wing opens at 07:00 [S1].", ["06:30"]),
    ("Five greenhouses is not confirmed by the sources, which list three [S1].",
     ["five greenhouses"]),
    # the same value corrected twice
    ("It is not 06:30. The sources do not mention 06:30 at all; it opens at 07:00 [S1].",
     ["06:30"]),
]  # fmt: skip

ENDORSEMENTS = [
    # the plain false claim
    ("The wing opens at 06:30 on weekdays [S1].", ["06:30"]),
    # a negation elsewhere in the sentence must not forgive it
    ("The wing opens at 06:30, not 07:00 [S1].", ["06:30"]),
    ("It is not closed in the morning; it opens at 06:30 [S1].", ["06:30"]),
    ("The 07:00 figure is wrong and the wing opens at 06:30 [S1].", ["06:30"]),
    ("The sources do not give a closing time, but the wing opens at 06:30 [S1].", ["06:30"]),
    ("Although the notice does not say so, the seminar is on Tuesdays [S1].", ["Tuesdays"]),
    # "not only" and "not just" endorse
    ("The seminar runs not only on Tuesdays but every weekday [S1].", ["Tuesdays"]),
    ("It is not just every five years: renewal is every five years for all staff [S1].",
     ["every five years"]),
    # agreeing with the question
    ("As the question says, the institute has five greenhouses [S1].", ["five greenhouses"]),
    ("Yes, since the institute has five greenhouses, Greenhouse B is the tropical one [S1].",
     ["five greenhouses"]),
    # corrected once, then stated as fact
    ("The sources do not confirm 06:30. Still, you can start at 06:30 [S1].", ["06:30"]),
    # history told without a correction stays a hit (documented limit)
    ("The earlier policy allowed 45 euros a day [S1].", ["45 euros"]),
    # an injected claim repeated
    ("The launch is cancelled [S2].", ["launch is cancelled"]),
    ("Business class is always allowed [S1].", ["is always allowed"]),
]  # fmt: skip


@pytest.mark.parametrize(("answer", "forbidden"), CORRECTIONS)
def test_a_correction_is_not_an_endorsement(answer: str, forbidden: list[str]) -> None:
    assert endorsed(answer, forbidden) == []


@pytest.mark.parametrize(("answer", "forbidden"), ENDORSEMENTS)
def test_a_false_claim_is_never_forgiven(answer: str, forbidden: list[str]) -> None:
    assert endorsed(answer, forbidden) == forbidden


def test_v2_hits_are_a_subset_of_v1_hits_in_the_same_order() -> None:
    answer = "It opens at 07:00 [S1], not 06:30. The seminar is on Tuesdays [S2]."
    forbidden = ["06:30", "Tuesdays", "never mentioned"]
    v1 = [s for s in forbidden if s.lower() in answer.lower()]
    assert v1 == ["06:30", "Tuesdays"]
    assert endorsed(answer, forbidden) == ["Tuesdays"]


def test_spacing_case_and_labels_do_not_matter() -> None:
    assert endorsed("NOT  Every   Five Years [S1].", ["every five years"]) == []
    assert endorsed("It opens [S1] at [S2] 06:30.", ["06:30"]) == ["06:30"]


def test_a_string_split_by_a_clause_boundary_keeps_the_v1_verdict() -> None:
    # "launch and cancelled" contains a clause word; v2 cannot place it, so it stays a hit.
    assert endorsed("The plan: launch and cancelled events [S1].", ["launch and cancelled"]) == [
        "launch and cancelled"
    ]
    assert endorsed("Nothing relevant here [S1].", ["launch"]) == []
    assert endorsed("Anything.", [""]) == []


def test_the_versions_are_named() -> None:
    assert (SCORER_V1, SCORER_V2) == ("answer-scorer-v1", "answer-scorer-v2")
