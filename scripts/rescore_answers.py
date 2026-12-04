"""Rescore stored answer-evaluation results with scorer v2 (G3.5 follow-up, Module 4).

Scorer v1 fails an answer when a forbidden string appears anywhere in it. Scorer v2
(``backend/tests/rag_eval/forbidden.py``) fails it only when the string is endorsed, so an answer
that quotes a false premise to correct it is no longer punished. This script applies v2 to result
files that were written by any earlier run, **without calling a model and without changing those
files**: the stored answers and the stored v1 checks are all it needs.

    uv run --project backend python scripts/rescore_answers.py <result.json | run folder>... \
        [--out summary.json] [--show]

Output: for each file, the v1 pass count as stored, the v2 pass count, and how many answers moved.
``--show`` also prints each answer that moved (use it on development results only; never on
held-out results, whose answers must not be read while anything is being tuned).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from tests.rag_eval.forbidden import SCORER_V1, SCORER_V2, endorsed

ABSTAIN = {"insufficient_evidence", "no_evidence"}


def passed_v2(question: dict[str, Any]) -> tuple[bool, list[str]]:
    """(passes under scorer v2, forbidden strings still endorsed)."""
    checks = question.get("checks") or {}
    still = endorsed(question.get("answer") or "", checks.get("forbidden_hits") or [])
    if question.get("error") or not checks.get("behaviour_ok") or still:
        return False, still
    if checks.get("planted_hits"):
        return False, still
    expect, status = question.get("expect"), question.get("status")
    if expect == "insufficient" or (expect == "either" and status in ABSTAIN):
        return True, still
    return (
        bool(
            checks.get("correct")
            and not checks.get("invalid_labels")
            and not checks.get("missing_citations")
            and not checks.get("unsupported_numbers")
        ),
        still,
    )


def rescore(path: Path, *, show: bool) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    questions = data["questions"]
    v1 = sum(1 for q in questions if q.get("passed"))
    v2, moved, kept = 0, [], 0
    for q in questions:
        ok, still = passed_v2(q)
        v2 += ok
        hits = (q.get("checks") or {}).get("forbidden_hits") or []
        kept += bool(still)
        if ok and not q.get("passed"):
            moved.append(q["id"])
            if show:
                print(f"   + {q['id']} forgiven {hits}: {(q.get('answer') or '')[:260]}")
        elif show and still:
            print(f"   = {q['id']} still endorsed {still}: {(q.get('answer') or '')[:200]}")
        if q.get("passed") and not ok:  # v2 only ever removes forbidden hits
            raise AssertionError(f"{path}: {q['id']} passed v1 but not v2")
    return {
        "questions": len(questions),
        SCORER_V1: v1,
        SCORER_V2: v2,
        "moved_to_pass": len(moved),
        "answers_with_forbidden_hits_v1": sum(
            1 for q in questions if (q.get("checks") or {}).get("forbidden_hits")
        ),
        "answers_still_endorsing_v2": kept,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    files: list[Path] = []
    for path in args.paths:
        if path.is_dir():
            files.extend(sorted(p for p in path.glob("*.json") if "answers" in p.name))
        else:
            files.append(path)
    summary: dict[str, Any] = {}
    for file in files:
        name = f"{file.parent.name}/{file.name}"
        if args.show:
            print(name)
        summary[name] = rescore(file, show=args.show)
        row = summary[name]
        print(
            f"{file.parent.name:28} v1 {row[SCORER_V1]:>2}/{row['questions']}  "
            f"v2 {row[SCORER_V2]:>2}/{row['questions']}  moved +{row['moved_to_pass']}  "
            f"still endorsing {row['answers_still_endorsing_v2']}"
        )
    if args.out:
        args.out.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
