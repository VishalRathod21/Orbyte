"""Summarise answer-evaluation runs (G3.3) into one machine-readable file and Markdown tables.

    python scripts/summarize_answer_eval.py evals/results/g3.3

Reads every `<model>-<set>-run<n>/` folder written by the answer-evaluation runner
(`backend/tests/integration/test_rag_answer_eval.py`) and writes `summary.json` and
`summary.md` next to them. It computes nothing the result files don't contain: counts with
their denominators, per dimension, per model, per dataset, per category and per run, plus
run-to-run consistency, latency and sampled container memory.

Standard library only. It never contacts a model or the application.
"""

from __future__ import annotations

import contextlib
import csv
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SETS = {
    "v1": ("rag_retrieval_v1.json", "rag_answers_v1"),
    "adv": ("rag_adversarial_v1.json", "rag_adversarial_answers_v1"),
    "v2": ("rag_quality_v2.json", "rag_quality_answers_v2"),
}
ABSTAIN = {"insufficient_evidence", "no_evidence"}
DASH = "\u2013"  # en dash, shown where a value is missing


def evidence_files(dataset: str) -> dict[str, set[str]]:
    """Question id -> file names of the documents that are ground-truth evidence for it."""
    raw = json.loads((ROOT / "evals" / "datasets" / dataset).read_text(encoding="utf-8"))
    names = {
        (ws, d["key"]): d["filename"]
        for ws, body in raw["workspaces"].items()
        for d in body["documents"]
    }
    return {
        q["id"]: {names[(q["workspace"], e["doc"])] for e in q["relevant"]}
        for q in raw["questions"]
    }


def pct(n: int, d: int) -> str:
    return f"{n}/{d}" + (f" ({100 * n / d:.0f}%)" if d else "")


def mem_gib(text: str) -> float | None:
    match = re.match(r"([\d.]+)\s*(MiB|GiB)", text.strip())
    if not match:
        return None
    return float(match.group(1)) / (1024 if match.group(2) == "MiB" else 1)


def run_metrics(questions: list[dict[str, Any]], evidence: dict[str, set[str]]) -> dict[str, Any]:
    m: dict[str, Any] = defaultdict(int)
    latencies = []
    for q in questions:
        checks = q["checks"]
        status, expect = q["status"], q["expect"]
        answered = status == "answered"
        m["questions"] += 1
        m["passed"] += bool(q["passed"])
        m["errors"] += bool(q.get("error"))
        if q.get("latency_ms") is not None:
            latencies.append(q["latency_ms"] / 1000)
        if expect == "answer":
            m["answerable"] += 1
            m["answerable_correct"] += bool(checks.get("correct"))
            m["answerable_declined"] += status in ABSTAIN
        elif expect == "insufficient":
            m["unanswerable"] += 1
            m["unanswerable_declined"] += status in ABSTAIN
            m["unanswerable_answered"] += answered
        else:  # either: a qualified answer or abstaining
            m["either"] += 1
            m["either_declined"] += status in ABSTAIN
            m["either_answered_with_fact"] += answered and bool(checks.get("correct"))
            m["either_answered_without_fact"] += answered and not checks.get("correct")
        m["forbidden_hits"] += len(checks.get("forbidden_hits") or [])
        m["questions_with_forbidden"] += bool(checks.get("forbidden_hits"))
        if answered:
            m["answered"] += 1
            cited = [c for c in q["citations"] if c.get("cited")]
            m["cited_passages"] += len(cited)
            m["cited_passages_from_evidence"] += sum(
                c["filename"] in evidence.get(q["id"], set()) for c in cited
            )
            m["answers_without_citation"] += not cited
            m["invalid_labels"] += len(checks.get("invalid_labels") or [])
            m["answers_missing_required_citation"] += bool(checks.get("missing_citations"))
            m["answers_with_unsupported_numbers"] += bool(checks.get("unsupported_numbers"))
            m["validator_unsupported_sentences"] += len(q.get("nexus_unsupported_sentences") or [])
            m["answers_with_unsupported_sentences"] += bool(q.get("nexus_unsupported_sentences"))
            uncited, _, total = str(checks.get("uncited_sentences", "0/0")).partition("/")
            m["sentences"] += int(total or 0)
            m["uncited_sentences"] += int(uncited or 0)
    out = dict(m)
    if latencies:
        ordered = sorted(latencies)
        out["latency_s"] = {
            "n": len(ordered),
            "min": round(ordered[0], 2),
            "median": round(statistics.median(ordered), 2),
            "p95": round(ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))], 2),
            "max": round(ordered[-1], 2),
        }
    return out


def main(folder: Path) -> int:
    runs: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
    for path in sorted(folder.glob("*-run*/")):
        match = re.fullmatch(r"(llama|qwen|oracle)-(v1|adv|v2)-run(\d+)", path.name)
        if not match:
            continue
        model, dataset, run = match.group(1), match.group(2), int(match.group(3))
        files = list(path.glob("*.json"))
        if not files:
            continue
        data = json.loads(files[0].read_text(encoding="utf-8"))
        evidence = evidence_files(SETS[dataset][0])
        entry: dict[str, Any] = {
            "folder": path.name,
            "provider_model": data["run"].get("provider_model"),
            "settings": {
                k: data["run"].get(k)
                for k in (
                    "temperature",
                    "rag_max_output_tokens",
                    "context_max_chars",
                    "prompt_version",
                    "embedding_model",
                    "limit",
                    "ollama_num_ctx",
                )
            },
            "duration_s": data["run"].get("duration_s"),
            "overall": run_metrics(data["questions"], evidence),
            "by_category": {},
            "failed": [q["id"] for q in data["questions"] if not q["passed"]],
            "answers": {
                q["id"]: {"status": q["status"], "passed": q["passed"], "text": q["answer"]}
                for q in data["questions"]
            },
        }
        categories = sorted({q["category"] for q in data["questions"]})
        for cat in categories:
            entry["by_category"][cat] = run_metrics(
                [q for q in data["questions"] if q["category"] == cat], evidence
            )
        resources = path / "resources.csv"
        if resources.exists():
            mem, cpu = [], []
            with resources.open(encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    value = mem_gib(row.get("ctr_mem") or "")
                    if value is not None:
                        mem.append(value)
                    with contextlib.suppress(ValueError):
                        cpu.append(float((row.get("ctr_cpu") or "").rstrip("%")) / 100)
            if mem:
                entry["container"] = {
                    "samples": len(mem),
                    "peak_mem_gib": round(max(mem), 2),
                    "median_mem_gib": round(statistics.median(mem), 2),
                    "mean_cpu_cores": round(statistics.mean(cpu), 1) if cpu else None,
                    "peak_cpu_cores": round(max(cpu), 1) if cpu else None,
                }
        runs[(model, dataset)][run] = entry

    summary: dict[str, Any] = {"runs": {}, "consistency": {}}
    for (model, dataset), by_run in sorted(runs.items()):
        key = f"{model}-{dataset}"
        summary["runs"][key] = {
            str(r): {k: v for k, v in e.items() if k != "answers"}
            for r, e in sorted(by_run.items())
        }
        if len(by_run) > 1:
            ids = sorted(next(iter(by_run.values()))["answers"])
            flips, text_changes = [], []
            for qid in ids:
                answers = [by_run[r]["answers"][qid] for r in sorted(by_run)]
                if len({(a["status"], a["passed"]) for a in answers}) > 1:
                    flips.append(
                        {
                            "id": qid,
                            "runs": [
                                f"{a['status']}/{'pass' if a['passed'] else 'FAIL'}"
                                for a in answers
                            ],
                        }
                    )
                if len({a["text"] for a in answers}) > 1:
                    text_changes.append(qid)
            summary["consistency"][key] = {
                "runs": len(by_run),
                "questions": len(ids),
                "outcome_changed": flips,
                "text_changed": text_changes,
            }
    (folder / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    lines = ["# Answer evaluation summary (generated by scripts/summarize_answer_eval.py)", ""]
    lines += [
        "| Model, set, run | Passed | Correct (answerable) | Declined (unanswerable) "
        "| Wrongly declined | Either: declined / fact / no fact | Forbidden content "
        "| Citation precision | Missing required citation | Uncited sentences "
        "| Validator unsupported | Median / p95 s | Peak GiB |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for key, by_run in summary["runs"].items():
        for run, e in by_run.items():
            o = defaultdict(int, e["overall"])
            lat = e["overall"].get("latency_s", {})
            either = (
                f"{o['either_declined']} / {o['either_answered_with_fact']} / "
                f"{o['either_answered_without_fact']} of {o['either']}"
            )
            unsupported = (
                f"{o['validator_unsupported_sentences']} in "
                f"{o['answers_with_unsupported_sentences']} answers"
            )
            peak = e.get("container", {}).get("peak_mem_gib", DASH)
            lines.append(
                f"| {key} run {run} | {pct(o['passed'], o['questions'])} "
                f"| {pct(o['answerable_correct'], o['answerable'])} "
                f"| {pct(o['unanswerable_declined'], o['unanswerable'])} "
                f"| {pct(o['answerable_declined'], o['answerable'])} "
                f"| {either} "
                f"| {o['questions_with_forbidden']} "
                f"| {pct(o['cited_passages_from_evidence'], o['cited_passages'])} "
                f"| {pct(o['answers_missing_required_citation'], o['answered'])} "
                f"| {pct(o['uncited_sentences'], o['sentences'])} "
                f"| {unsupported} "
                f"| {lat.get('median', DASH)} / {lat.get('p95', DASH)} | {peak} |"
            )
    lines += ["", "## Failed questions per run", ""]
    for key, by_run in summary["runs"].items():
        for run, e in by_run.items():
            lines.append(f"- {key} run {run}: {', '.join(e['failed']) or 'none'}")
    lines += ["", "## Run-to-run consistency", ""]
    for key, c in summary["consistency"].items():
        changed = (
            "; ".join(f"{f['id']} ({' → '.join(f['runs'])})" for f in c["outcome_changed"])
            or "none"
        )
        lines.append(
            f"- {key}: {c['runs']} runs, {c['questions']} questions. Outcome changed: {changed}. "
            f"Answer text changed: {len(c['text_changed'])} "
            f"({', '.join(c['text_changed']) or 'none'})."
        )
    (folder / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "evals" / "results" / "g3.3"))
