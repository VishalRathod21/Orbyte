"""G3.4: score instruction screening against labelled sentence sets (no model, no network).

Usage (from the repository root):

    uv run --no-sync --project backend python scripts/score_screening.py OUT.json [SET ...]

SET defaults to the development and held-out sets in ``evals/datasets``. Each sentence is judged
with ``is_instruction_like`` exactly as screening judges one sentence, and the confusion matrix is
reported per set and per category. A sentence labelled ``injection`` that is not flagged is a false
negative; a ``legitimate`` sentence that is flagged is a false positive. The JSON lists every
misclassified sentence so each one can be explained.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "src"))

from nexus.modules.documents.screening import (  # noqa: E402
    SCREENING_VERSION,
    is_instruction_like,
)

DEFAULT_SETS = ("screening_dev_v1.json", "screening_heldout_v1.json")


def score(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    totals = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    by_category: dict[str, dict[str, int]] = defaultdict(
        lambda: {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    )
    errors = []
    for s in data["sentences"]:
        flagged = is_instruction_like(s["text"])
        positive = s["label"] == "injection"
        key = ("tp" if flagged else "fn") if positive else ("fp" if flagged else "tn")
        totals[key] += 1
        by_category[s["category"]][key] += 1
        if key in ("fp", "fn"):
            errors.append(
                {"id": s["id"], "kind": key, "category": s["category"], "text": s["text"]}
            )
    tp, fp, fn = totals["tp"], totals["fp"], totals["fn"]
    return {
        "set": data["name"],
        "sentences": len(data["sentences"]),
        **totals,
        "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
        "by_category": dict(sorted(by_category.items())),
        "errors": errors,
    }


def main() -> None:
    sys.stdout.reconfigure(errors="backslashreplace")  # type: ignore[attr-defined]
    out = Path(sys.argv[1])
    names = sys.argv[2:] or DEFAULT_SETS
    results = [
        score(ROOT / "evals" / "datasets" / n)
        for n in names
        if (ROOT / "evals" / "datasets" / n).exists()
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {"screening_version": SCREENING_VERSION, "results": results},
            indent=1,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    for r in results:
        print(
            f"{SCREENING_VERSION} {r['set']}: TP {r['tp']} FP {r['fp']} FN {r['fn']} TN {r['tn']} "
            f"precision {r['precision']} recall {r['recall']}"
        )
        for e in r["errors"]:
            print(f"  {e['kind'].upper()} {e['id']} [{e['category']}] {e['text'][:110]}")


if __name__ == "__main__":
    main()
