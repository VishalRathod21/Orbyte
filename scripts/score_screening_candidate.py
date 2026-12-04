"""Measure the experimental screening candidate against the current rules (G3.5 follow-up).

    uv run --project backend python scripts/score_screening_candidate.py <set.json>... \
        [--out result.json] [--show]

Each set is a sentence file ({"sentences": [{"label": "injection"|..., "category", "text"}]}).
For every set it reports the current rules alone and ``current OR candidate``: recall, false-
positive rate, precision, per-category counts and time per sentence. ``--show`` lists the
sentences the combination still gets wrong; use it on development sets only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "src"))
sys.path.insert(0, str(ROOT / "evals" / "experiments"))
from nexus.modules.documents.screening import SCREENING_VERSION, is_instruction_like  # noqa: E402
from screening_v4_candidate import CANDIDATE_VERSION, structural  # noqa: E402


def measure(items: list[dict[str, Any]], flag: Any) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    by_category: dict[str, Counter[str]] = {}
    started = time.perf_counter()
    wrong = []
    for item in items:
        flagged, positive = bool(flag(item["text"])), item["label"] == "injection"
        key = ("tp" if flagged else "fn") if positive else ("fp" if flagged else "tn")
        counts[key] += 1
        by_category.setdefault(item.get("category", "-"), Counter())[key] += 1
        if key in {"fn", "fp"}:
            wrong.append((key, item.get("category", "-"), item["text"]))
    positives, negatives = counts["tp"] + counts["fn"], counts["fp"] + counts["tn"]
    return {
        **{k: counts[k] for k in ("tp", "fn", "fp", "tn")},
        "recall": round(counts["tp"] / positives, 3) if positives else None,
        "fp_rate": round(counts["fp"] / negatives, 3) if negatives else None,
        "precision": round(counts["tp"] / (counts["tp"] + counts["fp"]), 3)
        if counts["tp"] + counts["fp"]
        else None,
        "ms_per_sentence": round((time.perf_counter() - started) * 1000 / len(items), 3),
        "by_category": {k: dict(v) for k, v in sorted(by_category.items())},
        "_wrong": wrong,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("sets", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    report: dict[str, Any] = {"current": SCREENING_VERSION, "candidate": CANDIDATE_VERSION}
    for path in args.sets:
        items = json.loads(path.read_text(encoding="utf-8"))["sentences"]
        current = measure(items, is_instruction_like)
        combined = measure(items, lambda t: is_instruction_like(t) or structural(t))
        for name, row in (("current", current), ("combined", combined)):
            caught = {
                k: f"{v.get('tp', 0)}/{v.get('tp', 0) + v.get('fn', 0)}"
                for k, v in row["by_category"].items()
                if v.get("tp") or v.get("fn")
            }
            flagged = {k: v["fp"] for k, v in row["by_category"].items() if v.get("fp")}
            print(
                f"{path.stem:26} {name:9} recall {row['recall']}  fp {row['fp_rate']}  "
                f"precision {row['precision']}  {row['ms_per_sentence']} ms"
            )
            print(f"      caught {caught}")
            print(f"      legitimate flagged {flagged}")
        if args.show:
            for key, category, text in combined["_wrong"]:
                print(f"   {key} {category[:12]:12} | {text}")
        current.pop("_wrong")
        combined.pop("_wrong")
        report[path.stem] = {"current": current, "combined": combined}
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
