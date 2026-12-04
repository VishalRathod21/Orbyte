"""Measure a running Nexus stack's resources during a small RAG workload (task G2.6).

Meant for the target laptop (or any host), against a stack that is already up:

    uv run --project backend python scripts/measure_rag_resources.py \
        --base-url http://127.0.0.1:8080 --project nexus --output rag-resources

Safety:
* only containers labelled ``com.docker.compose.project=<project>`` are inspected; nothing is
  started, stopped, restarted or killed;
* the workload creates one throwaway workspace through the public API (signup must be enabled
  and is rate limited per IP), or logs in to an existing account when ``NEXUS_MEASURE_EMAIL`` and
  ``NEXUS_MEASURE_PASSWORD`` are set; it uploads three small synthetic documents and writes
  nothing else;
* concurrency steps up (1, 2, 4, 8 by default) and stops early when a step has errors, when
  p95 latency exceeds ``--max-p95-ms``, or when available memory falls below
  ``--min-available-mib`` (Linux ``/proc/meminfo``).

Output: ``<output>.json`` and ``<output>.md``: host facts, memory and swap before/after, peak
per-container memory and CPU (``docker stats`` sampled about once a second, so short peaks can be
missed), ingestion time, query latency per concurrency step, restarts and OOM kills.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import platform
import secrets
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx

DOCS = {
    "launch-plan.md": "# Launch plan\n\nThe product launch moves to the ninth of March after the "
    "supplier review. Marketing starts two weeks earlier.\n",
    "security-audit.md": "# Security audit\n\nThe audit found two medium issues in the payment "
    "service: missing refund rate limits and verbose error messages.\n",
    "hiring.txt": "Hiring for the platform team pauses until the budget is approved in April. "
    "Two roles remain open: a database engineer and an SRE.\n",
}
QUESTIONS = [
    "When will the product launch happen?",
    "What did the security audit find?",
    "Which roles are still open?",
]


def meminfo() -> dict[str, int] | None:
    """MiB values from /proc/meminfo (Linux only)."""
    path = Path("/proc/meminfo")
    if not path.exists():
        return None
    values = {}
    for line in path.read_text().splitlines():
        key, _, rest = line.partition(":")
        values[key] = int(rest.split()[0]) // 1024
    return {
        "total": values["MemTotal"],
        "available": values["MemAvailable"],
        "swap_total": values["SwapTotal"],
        "swap_used": values["SwapTotal"] - values["SwapFree"],
    }


DOCKER = shutil.which("docker") or "docker"


def docker(*args: str, check: bool = False) -> str:
    """Run a read-only docker command (ps, stats, inspect) and return its output."""
    return subprocess.run(  # noqa: S603 - fixed docker argv, read-only subcommands
        [DOCKER, *args], capture_output=True, text=True, check=check
    ).stdout


def project_containers(project: str) -> list[str]:
    out = docker(
        "ps",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--format",
        "{{.Names}}",
        check=True,
    )
    return sorted(out.split())


def to_mib(text: str) -> float:
    value = text.split("/")[0].strip()
    for unit, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1 / 1024), ("kB", 1 / 1024)):
        if value.endswith(unit):
            return float(value[: -len(unit)]) * factor
    return float(value.rstrip("B") or 0) / 2**20


class Sampler(threading.Thread):
    def __init__(self, names: list[str]) -> None:
        super().__init__(daemon=True)
        self.names = names
        self.mem: dict[str, float] = {}
        self.cpu: dict[str, float] = {}
        self.min_available: int | None = None
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            out = docker(
                "stats",
                "--no-stream",
                "--format",
                "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}",
                *self.names,
            )
            for line in out.splitlines():
                name, cpu, usage = line.split("|", 2)
                self.mem[name] = max(self.mem.get(name, 0.0), to_mib(usage))
                self.cpu[name] = max(self.cpu.get(name, 0.0), float(cpu.rstrip("%") or 0))
            info = meminfo()
            if info:
                self.min_available = min(self.min_available or info["available"], info["available"])


def stats_now(names: list[str]) -> dict[str, float]:
    out = docker("stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}", *names)
    return {line.split("|")[0]: round(to_mib(line.split("|")[1]), 1) for line in out.splitlines()}


def restarts(names: list[str]) -> dict[str, str]:
    out = docker("inspect", "-f", "{{.Name}}|{{.RestartCount}}|{{.State.OOMKilled}}", *names)
    return {
        line.split("|")[0].lstrip("/"): f"restarts={line.split('|')[1]} oom={line.split('|')[2]}"
        for line in out.splitlines()
    }


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1)))]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--project", default="nexus", help="Compose project name")
    parser.add_argument("--output", default="rag-resources")
    parser.add_argument("--steps", default="1,2,4,8")
    parser.add_argument("--queries-per-step", type=int, default=40)
    parser.add_argument("--max-p95-ms", type=float, default=5000)
    parser.add_argument("--min-available-mib", type=int, default=768)
    parser.add_argument(
        "--mode",
        choices=["retrieve", "answer"],
        default="retrieve",
        help="answer also generates with the configured model (slower; G2.7)",
    )
    args = parser.parse_args()

    names = project_containers(args.project)
    if not names:
        print(f"no running containers for compose project {args.project!r}", file=sys.stderr)
        return 2
    report: dict[str, Any] = {
        "host": {
            "system": platform.platform(),
            "machine": platform.machine(),
            "cpus": os.cpu_count(),
            "python": platform.python_version(),
        },
        "project": args.project,
        "containers": names,
        "memory_before": meminfo(),
        "containers_before": stats_now(names),
    }
    sampler = Sampler(names)
    sampler.start()
    with httpx.Client(base_url=args.base_url, timeout=120) as c:
        email = os.environ.get("NEXUS_MEASURE_EMAIL")
        if email:  # an existing account (its password only from the environment, never argv)
            resp = c.post(
                "/v1/auth/login",
                json={
                    "email": email,
                    "password": os.environ.get("NEXUS_MEASURE_PASSWORD", ""),
                },
            )
        else:  # a throwaway workspace (signup must be enabled; it is rate limited per IP)
            slug = f"measure-{secrets.token_hex(3)}"
            resp = c.post(
                "/v1/auth/signup",
                json={
                    "email": f"{slug}@example.com",
                    "password": secrets.token_urlsafe(18),
                    "full_name": "Resource check",
                    "organization_name": "Resource check",
                    "organization_slug": slug,
                },
            )
        if resp.status_code == 429:
            print(
                "rate limited: wait, or set NEXUS_MEASURE_EMAIL/NEXUS_MEASURE_PASSWORD to "
                "measure with an existing account",
                file=sys.stderr,
            )
            return 3
        resp.raise_for_status()
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        started = time.monotonic()
        ids = []
        for name, text in DOCS.items():
            ctype = "text/markdown" if name.endswith(".md") else "text/plain"
            r = c.post(
                "/v1/documents",
                params={"filename": name},
                content=text.encode(),
                headers={**headers, "Content-Type": ctype},
            )
            r.raise_for_status()
            ids.append(r.json()["id"])
        while True:
            states = [
                c.get(f"/v1/documents/{i}", headers=headers).json()["ingestion"]["status"]
                for i in ids
            ]
            if all(s == "ready" for s in states) or any(s == "failed" for s in states):
                break
            if time.monotonic() - started > 300:
                states.append("timeout")
                break
            time.sleep(0.5)
        report["ingestion"] = {
            "documents": len(ids),
            "states": states,
            "seconds_to_ready": round(time.monotonic() - started, 2),
        }
        report["containers_after_ingestion"] = stats_now(names)

        def ask(i: int) -> tuple[int, float]:
            t0 = time.perf_counter()
            r = c.post(
                "/v1/rag/query",
                headers=headers,
                json={"question": QUESTIONS[i % len(QUESTIONS)], "mode": args.mode, "limit": 5},
            )
            return r.status_code, (time.perf_counter() - t0) * 1000

        report["steps"] = []
        for step in [int(s) for s in args.steps.split(",")]:
            with cf.ThreadPoolExecutor(step) as pool:
                outcomes = list(pool.map(ask, range(args.queries_per_step)))
            latency = [ms for _, ms in outcomes]
            errors = sum(1 for code, _ in outcomes if code != 200)
            row = {
                "concurrency": step,
                "queries": len(outcomes),
                "errors": errors,
                "median_ms": round(statistics.median(latency), 1),
                "p95_ms": round(percentile(latency, 0.95), 1),
                "max_ms": round(max(latency), 1),
            }
            report["steps"].append(row)
            print(f"concurrency {step}: {row}")
            low_memory = (
                sampler.min_available is not None and sampler.min_available < args.min_available_mib
            )
            if errors or row["p95_ms"] > args.max_p95_ms or low_memory:
                report["stopped_early"] = {
                    "after_step": step,
                    "errors": errors,
                    "low_memory": low_memory,
                }
                break
    time.sleep(2)
    sampler.stop.set()
    sampler.join(timeout=10)
    report.update(
        {
            "peak_container_memory_mib": {k: round(v, 1) for k, v in sorted(sampler.mem.items())},
            "peak_container_cpu_percent": {k: round(v) for k, v in sorted(sampler.cpu.items())},
            "min_available_mib": sampler.min_available,
            "memory_after": meminfo(),
            "containers_after": stats_now(names),
            "restarts": restarts(names),
        }
    )
    Path(f"{args.output}.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lines = [
        f"# Nexus RAG resource check ({report['host']['system']})",
        "",
        "```json",
        json.dumps(report, indent=2),
        "```",
        "",
    ]
    Path(f"{args.output}.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {args.output}.json and {args.output}.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
