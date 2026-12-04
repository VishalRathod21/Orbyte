"""Nexus operational check for a single-host Compose deployment. Standard library only.

    python3 deploy/ops/nexus_ops_check.py [--backup-dir /var/backups/nexus] [--json] -- \
        docker compose -f deploy/compose/docker-compose.prod.yml \
        -f deploy/compose/ollama.override.yml -f deploy/compose/public-demo.override.yml \
        --env-file .env --env-file deploy/compose/prod.env --profile app

It runs the "daily look" of docs/amd64-runbook.md (section 8) and exits non-zero when something
needs a person, so a scheduler (cron, a systemd timer) can turn it into an alert:

    exit 0  nothing found        exit 1  warnings only        exit 2  at least one critical finding

It READS only: `compose ps`, `docker inspect`, `docker stats`, `rabbitmqctl list_queues`, the
api's own /readyz from inside the container, the backup manifests and the disk's free space. It
changes nothing, restarts nothing and prints no secret (it never reads the env files itself).

What it looks for, and why:
  * a long-running service that is not running or not healthy; a one-off job that failed;
  * a container killed for memory, or one that restarted;
  * a container near its memory limit. An api container AT its limit freezes for seconds at a
    time (Milestone 7 report, section 15.16, Phase 5): warn from 85 %, critical from 95 %;
  * a work queue without a consumer, a backlog, or messages in a dead-letter queue;
  * readiness (database, Redis, broker, Qdrant) not green;
  * no verified backup newer than --max-backup-age-hours (only with --backup-dir);
  * little free disk space: under 10 % AND under 50 GiB free (warning), under 5 % AND under
    20 GiB, or under 2 GiB (critical). Both conditions, so a very large disk with a small free
    percentage but hundreds of GiB free is not reported.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ONE_OFF = frozenset({"migrate", "seaweedfs-init", "embedding-model-pull", "ollama-model-pull"})
WORK_QUEUES = (
    "default",
    "evals",
    "ingest",
    "ingest_bulk",
    "agents",
    "agents_priority",
    "retention",
)
NO_HEALTHCHECK = frozenset({"beat"})
READYZ = ("import json,urllib.request,urllib.error\n"
          "try:\n r=urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=10);print(r.status,json.loads(r.read()).get('status'))\n"
          "except urllib.error.HTTPError as e:\n print(e.code,'not_ready')\n")  # fmt: skip


@dataclass(frozen=True)
class Thresholds:
    memory_warn_percent: float = 85.0
    memory_critical_percent: float = 95.0
    queue_backlog: int = 100
    max_backup_age_hours: float = 26.0
    disk_warn_free_percent: float = 10.0
    disk_warn_free_gib: float = 50.0
    disk_critical_free_percent: float = 5.0
    disk_critical_free_gib: float = 20.0
    disk_floor_gib: float = 2.0


@dataclass(frozen=True)
class Finding:
    level: str  # "warning" | "critical"
    code: str
    message: str


@dataclass
class Snapshot:
    """Everything the check read. Plain data, so the rules can be tested without Docker."""

    services: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # name -> state, health, exit_code, restarts, oom, memory_percent
    queues: dict[str, tuple[int, int]] | None = (
        None  # name -> (messages, consumers); None = could not be read
    )
    readyz: tuple[int, str] | None = (
        None  # (HTTP status, "ready" | "not_ready"); None = could not be read
    )
    newest_verified_backup_age_hours: float | None = None  # None = no verified backup found
    backup_dir_checked: bool = False
    disk_free: dict[str, tuple[float, float]] = field(
        default_factory=dict
    )  # path -> (free %, free GiB)


def evaluate(snap: Snapshot, limits: Thresholds = Thresholds()) -> list[Finding]:
    """The rules. Pure: the same snapshot always gives the same findings."""
    out: list[Finding] = []

    def add(level: str, code: str, message: str) -> None:
        out.append(Finding(level, code, message))

    if not snap.services:
        add("critical", "no_services", "no container of this Compose project was found")
    for name, s in sorted(snap.services.items()):
        if name in ONE_OFF:
            if s.get("state") == "exited" and s.get("exit_code") not in (0, None):
                add(
                    "critical",
                    "job_failed",
                    f"one-off job {name} exited with code {s.get('exit_code')}",
                )
            continue
        if s.get("state") != "running":
            add("critical", "not_running", f"{name} is {s.get('state') or 'missing'}")
            continue
        health = s.get("health") or ""
        if name not in NO_HEALTHCHECK and health not in ("healthy", ""):
            add("critical", "unhealthy", f"{name} is {health}")
        if s.get("oom"):
            add("critical", "oom_killed", f"{name} was killed for memory")
        if (s.get("restarts") or 0) > 0:
            add("warning", "restarted", f"{name} restarted {s['restarts']} time(s)")
        mem = s.get("memory_percent")
        if mem is not None:
            if mem >= limits.memory_critical_percent:
                add("critical", "memory_at_limit", f"{name} uses {mem:.0f} % of its memory limit")
            elif mem >= limits.memory_warn_percent:
                add("warning", "memory_high", f"{name} uses {mem:.0f} % of its memory limit")

    if snap.queues is None:
        add("critical", "queues_unreadable", "RabbitMQ's queues could not be read")
    else:
        for q in WORK_QUEUES:
            if q not in snap.queues:
                add("warning", "queue_missing", f"queue {q} does not exist (yet)")
                continue
            messages, consumers = snap.queues[q]
            if consumers == 0:
                add(
                    "critical",
                    "queue_without_consumer",
                    f"queue {q} has no consumer ({messages} waiting)",
                )
            elif messages > limits.queue_backlog:
                add("warning", "queue_backlog", f"queue {q} has {messages} waiting messages")
        for q, (messages, _) in sorted(snap.queues.items()):
            if q.startswith("dlq.") and messages > 0:
                add("warning", "dead_letters", f"{q} holds {messages} message(s)")

    if snap.readyz is None:
        add("critical", "readyz_unreadable", "the api's /readyz could not be read")
    elif snap.readyz != (200, "ready"):
        add("critical", "not_ready", f"/readyz answered {snap.readyz[0]} {snap.readyz[1]}")

    if snap.backup_dir_checked:
        age = snap.newest_verified_backup_age_hours
        if age is None:
            add("critical", "no_verified_backup", "no verified backup was found")
        elif age > limits.max_backup_age_hours:
            add("warning", "backup_old", f"the newest verified backup is {age:.0f} h old")

    for path, (percent, gib) in sorted(snap.disk_free.items()):
        text = f"{path}: {percent:.0f} % free ({gib:.0f} GiB)"
        critical = (
            percent < limits.disk_critical_free_percent and gib < limits.disk_critical_free_gib
        )
        if critical or gib < limits.disk_floor_gib:
            add("critical", "disk_almost_full", text)
        elif percent < limits.disk_warn_free_percent and gib < limits.disk_warn_free_gib:
            add("warning", "disk_low", text)
    return out


def exit_code(findings: list[Finding]) -> int:
    if any(f.level == "critical" for f in findings):
        return 2
    return 1 if findings else 0


# ----------------------------------------------------------------------------- reading (I/O)


def _run(cmd: list[str], timeout: float = 60) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603 - the operator's own compose command
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, type(exc).__name__
    return r.returncode, r.stdout


def parse_ps(text: str) -> list[dict[str, Any]]:
    """`docker compose ps --format json`: one JSON array, or one object per line (newer Compose)."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return list(json.loads(text))
    return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]


def parse_queues(text: str) -> dict[str, tuple[int, int]]:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            out[parts[0]] = (int(parts[1]), int(parts[2]))
    return out


def newest_verified_backup_age_hours(directory: Path, now: datetime) -> float | None:
    newest: datetime | None = None
    for manifest in directory.glob("nexus-*.json"):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            when = datetime.strptime(
                manifest.stem.removeprefix("nexus-"), "%Y%m%dT%H%M%SZ"
            ).replace(tzinfo=UTC)
        except (OSError, ValueError):
            continue
        if (
            data.get("verified")
            and manifest.with_suffix(".dump").exists()
            and (newest is None or when > newest)
        ):
            newest = when
    return None if newest is None else (now - newest).total_seconds() / 3600


def collect(compose: list[str], backup_dir: Path | None) -> Snapshot:
    snap = Snapshot()
    code, out = _run([*compose, "ps", "-a", "--format", "json"])
    ids: dict[str, str] = {}
    if code == 0:
        for c in parse_ps(out):
            name = str(c.get("Service") or "")
            if not name:
                continue
            snap.services[name] = {"state": str(c.get("State") or "").lower(),
                                   "health": str(c.get("Health") or "").lower(),
                                   "exit_code": c.get("ExitCode")}  # fmt: skip
            ids[str(c.get("ID") or c.get("Name") or "")] = name
    if ids:
        code, out = _run(
            ["docker", "inspect", "-f", "{{.Id}}|{{.RestartCount}}|{{.State.OOMKilled}}", *ids]
        )
        by_prefix = {k[:12]: v for k, v in ids.items()}
        for line in out.splitlines() if code == 0 else []:
            cid, restarts, oom = [*line.split("|"), "", ""][:3]
            name = ids.get(cid) or by_prefix.get(cid[:12])
            if name:
                snap.services[name] |= {"restarts": int(restarts or 0), "oom": oom == "true"}
        running = [k for k, v in ids.items() if snap.services[v]["state"] == "running"]
        code, out = (
            _run(["docker", "stats", "--no-stream", "--format", "{{.ID}}|{{.MemPerc}}", *running])
            if running
            else (1, "")
        )
        for line in out.splitlines() if code == 0 else []:
            cid, _, perc = line.partition("|")
            name = ids.get(cid) or by_prefix.get(cid[:12])
            if name and perc.strip().endswith("%"):
                snap.services[name]["memory_percent"] = float(perc.strip().rstrip("%"))
    code, out = _run(
        [
            *compose,
            "exec",
            "-T",
            "rabbitmq",
            "rabbitmqctl",
            "-q",
            "list_queues",
            "name",
            "messages",
            "consumers",
        ]
    )
    snap.queues = parse_queues(out) if code == 0 else None
    code, out = _run([*compose, "exec", "-T", "api", "python", "-c", READYZ])
    parts = out.split()
    snap.readyz = (
        (int(parts[0]), parts[1]) if code == 0 and len(parts) >= 2 and parts[0].isdigit() else None
    )
    paths = [Path("/")]
    if backup_dir is not None:
        snap.backup_dir_checked = True
        snap.newest_verified_backup_age_hours = newest_verified_backup_age_hours(
            backup_dir, datetime.now(UTC)
        )
        paths.append(backup_dir)
    for p in paths:
        try:
            usage = shutil.disk_usage(p)
        except OSError:
            continue
        snap.disk_free[str(p)] = (100.0 * usage.free / usage.total, usage.free / 2**30)
    return snap


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    compose: list[str] = []
    if "--" in args:
        i = args.index("--")
        args, compose = args[:i], args[i + 1 :]
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--backup-dir",
        type=Path,
        help="directory of nexus_backup.py; checks the newest verified backup's age",
    )
    parser.add_argument(
        "--max-backup-age-hours", type=float, default=Thresholds.max_backup_age_hours
    )
    parser.add_argument("--memory-warn-percent", type=float, default=Thresholds.memory_warn_percent)
    parser.add_argument(
        "--json", action="store_true", help="print the snapshot and the findings as JSON"
    )
    ns = parser.parse_args(args)
    if not compose:
        parser.error("give the compose command after `--`")
    limits = Thresholds(
        memory_warn_percent=ns.memory_warn_percent, max_backup_age_hours=ns.max_backup_age_hours
    )
    snap = collect(compose, ns.backup_dir)
    findings = evaluate(snap, limits)
    code = exit_code(findings)
    if ns.json:
        print(
            json.dumps(
                {"exit": code, "findings": [asdict(f) for f in findings], "snapshot": asdict(snap)},
                indent=2,
            )
        )
    else:
        for f in findings:
            print(f"{f.level.upper():8} {f.code}: {f.message}")
        running = sum(1 for s in snap.services.values() if s.get("state") == "running")
        print(
            f"{'OK' if code == 0 else 'ATTENTION'}: {len(findings)} finding(s); "
            f"{running} container(s) running; exit {code}"
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
