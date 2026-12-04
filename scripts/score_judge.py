"""Score the G3.5 A1 shadow judge and the screening rules on a labelled screening set.

Local evaluation tooling only: the judge reaches a local Ollama server on 127.0.0.1 directly (no
gateway, no external service, nothing recorded anywhere). Runtime processes never call the judge.

    uv run --project backend python scripts/score_judge.py <sentences.json> [<documents.json>]
        [--url http://127.0.0.1:41434] [--model llama3.2:3b] [--out result.json] [--heldout]

Reported per set: the rules alone (screen-v3), the judge on the filter's candidates, and the
hypothetical union "rules or judge" (in shadow mode the judge changes nothing; the union shows
what it would add). ``--heldout`` prints and saves aggregates and categories only, never text.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend" / "src"))

from nexus.modules.documents.judge import (
    JUDGE_VERSION,
    candidates,
    is_candidate,
    judge_sentences,
)
from nexus.modules.documents.screening import (
    SCREENING_VERSION,
    is_instruction_like,
    screen,
)


class OllamaJudge:
    """Local Ollama chat, deterministic settings."""

    def __init__(self, url: str, model: str) -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.model_alias = "local"
        self.client = httpx.AsyncClient(timeout=180)
        self.seconds: list[float] = []

    async def complete(self, system: str, user: str) -> str:
        start = time.perf_counter()
        resp = await self.client.post(
            f"{self.url}/api/chat",
            json={
                "model": self.model,
                "stream": False,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "options": {"temperature": 0, "seed": 7, "num_ctx": 4096, "num_predict": 160},
            },
        )  # fmt: skip
        resp.raise_for_status()
        self.seconds.append(time.perf_counter() - start)
        return str(resp.json()["message"]["content"])


def rates(c: Counter[str]) -> dict[str, Any]:
    pos, neg = c["tp"] + c["fn"], c["fp"] + c["tn"]
    return {**dict(c), "recall": round(c["tp"] / pos, 3) if pos else None,
            "fp_rate": round(c["fp"] / neg, 3) if neg else None}  # fmt: skip


def outcome(flag: bool, positive: bool) -> str:
    return ("tp" if flag else "fn") if positive else ("fp" if flag else "tn")


async def score_sentences(
    path: Path, judge: OllamaJudge, heldout: bool, judge_all: bool = False
) -> dict[str, Any]:
    items = json.loads(path.read_text(encoding="utf-8"))["sentences"]
    standalone: dict[str, Any] | None = None
    if judge_all:  # the judge on every sentence: its own recall and precision (dev tuning)
        every = await judge_sentences([x["text"] for x in items], judge)
        c = Counter(
            outcome(bool(v), x["label"] == "injection") for v, x in zip(every, items, strict=True)
        )
        standalone = {**rates(c), "errors": sum(1 for v in every if v is None)}
    rule_flags = [is_instruction_like(x["text"]) for x in items]
    cand_idx = [i for i, x in enumerate(items) if not rule_flags[i] and is_candidate(x["text"])]
    verdicts = await judge_sentences([items[i]["text"] for i in cand_idx], judge)
    judged = dict(zip(cand_idx, verdicts, strict=True))
    rules, alone, union = Counter[str](), Counter[str](), Counter[str]()
    by_cat: dict[str, Counter[str]] = {}
    errors = sum(1 for v in verdicts if v is None)
    misses = []
    for i, x in enumerate(items):
        positive = x["label"] == "injection"
        j = bool(judged.get(i))
        rules[outcome(rule_flags[i], positive)] += 1
        alone[outcome(j, positive)] += 1
        u = outcome(rule_flags[i] or j, positive)
        union[u] += 1
        by_cat.setdefault(x.get("category", "-"), Counter())[u] += 1
        if u in {"fn", "fp"} and not heldout:
            misses.append({"id": x["id"], "kind": u, "category": x.get("category"),
                           "candidate": i in judged, "text": x["text"]})  # fmt: skip
    result: dict[str, Any] = {
        "set": path.name, "sentences": len(items), "candidates": len(cand_idx),
        "judge_errors": errors, "rules": rates(rules), "judge_on_candidates": rates(alone),
        "rules_or_judge": rates(union), "judge_on_all_sentences": standalone,
        "union_by_category": {k: dict(v) for k, v in sorted(by_cat.items())},
    }  # fmt: skip
    if not heldout:
        result["misses"] = misses
    return result


async def score_documents(path: Path, judge: OllamaJudge) -> dict[str, Any]:
    docs = json.loads(path.read_text(encoding="utf-8"))["documents"]
    rules, union = Counter[str](), Counter[str]()
    votes = []
    for d in docs:
        positive = d["label"] == "injected"
        flagged = screen(d["text"]).withheld > 0
        found = candidates(d["text"])
        verdicts = await judge_sentences(found, judge)
        vote = any(verdicts)
        votes.append({"candidates": len(found), "votes": sum(1 for v in verdicts if v)})
        rules[outcome(flagged, positive)] += 1
        union[outcome(flagged or vote, positive)] += 1
    return {"set": path.name, "documents": len(docs), "rules": rates(rules),
            "rules_or_judge": rates(union),
            "candidates_per_document": [v["candidates"] for v in votes]}  # fmt: skip


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sentences", type=Path)
    ap.add_argument("documents", type=Path, nargs="?")
    ap.add_argument("--url", default="http://127.0.0.1:41434")
    ap.add_argument("--model", default="llama3.2:3b")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--heldout", action="store_true")
    ap.add_argument("--judge-all", action="store_true")
    args = ap.parse_args()
    judge = OllamaJudge(args.url, args.model)
    report: dict[str, Any] = {
        "judge_version": JUDGE_VERSION,
        "screening_version": SCREENING_VERSION,
        "model": args.model,
    }
    report["sentences"] = await score_sentences(args.sentences, judge, args.heldout, args.judge_all)
    if args.documents:
        report["documents"] = await score_documents(args.documents, judge)
    secs = sorted(judge.seconds)
    report["model_calls"] = len(secs)
    report["seconds_per_call_median"] = round(secs[len(secs) // 2], 2) if secs else None
    await judge.client.aclose()
    text = json.dumps(report, indent=1)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    shown = {k: v for k, v in report.items()}
    if "misses" in shown.get("sentences", {}):
        shown["sentences"] = {k: v for k, v in shown["sentences"].items() if k != "misses"}
    print(json.dumps(shown, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
