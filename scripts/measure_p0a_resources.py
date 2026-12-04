#!/usr/bin/env python3
"""P0a resource baseline (Task 4B section 4 procedure and approved thresholds).

Run on the target Linux host from the repository root (stdlib only, no sudo):

    python3 scripts/measure_p0a_resources.py --env-file .env --project nexus-p0a \\
        --out ~/p0a-baseline

Every Compose command uses one project (default `nexus-p0a`), so the run never starts, inspects
or stops containers of another project such as the everyday `nexus` stack.

Phases:
  1. environment record and a host baseline BEFORE the stack starts;
  2. `docker compose -p <project> --profile app up -d --wait`;
  3. a 15-minute stability window from the moment every service is healthy: /readyz every 10 s,
     health states every 10 s, three idle samples at 5, 10 and 15 minutes;
  4. restart counts, OOM kills and a worker ping at the end; then evaluation.

Cleanup: once `up` has been invoked, `docker compose -p <project> --profile app down` (never -v,
never prune: volumes and other projects are untouched) runs in a `finally` block, so it also runs
when startup, migration, readiness or measurement fails, on Ctrl+C and on SIGTERM/SIGHUP. It is
skipped with --skip-start (the script did not start that stack) and with --no-teardown.

Host metrics come straight from /proc (meminfo, vmstat swap counters, PSI, oom_kill). With
--proc-source docker they are read from inside the Docker VM instead (Docker Desktop reference
runs only: those numbers describe the VM, not a laptop, and do not qualify for acceptance).

Exit code: 0 PASS (warnings allowed), 1 FAIL, 2 could not run, 3 cleanup failed (containers of
the project may still exist; the manual command is printed), 130 interrupted, 143 terminated.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import signal
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MIB = 1024 * 1024
DEFAULT_PROJECT = "nexus-p0a"
# Docker Compose's own rule for project names.
_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_TERMINATING_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)
)

# Approved thresholds (Task 4B section 4). Do not tune these to make a run pass.
MEM_AVAILABLE_FAIL_PCT = 10.0
MEM_AVAILABLE_WARN_PCT = 20.0
SWAP_ACTIVE_SECONDS_FAIL = 3  # of 5 one-second intervals, in any sample
SWAP_GROWTH_FAIL_MIB = 64.0
PSI_SOME_AVG60_FAIL = 5.00
PSI_FULL_AVG60_FAIL = 1.00
PSI_SOME_AVG60_WARN = 0.50
LIMIT_USAGE_WARN_PCT = 80.0
READYZ_LATENCY_WARN_S = 1.0

# Gathers every host metric in one process (so it can also run inside the Docker VM).
PROBE = r"""
import json, time
def kv(path):
    out = {}
    for line in open(path):
        k, _, v = line.partition(":") if ":" in line else line.partition(" ")
        out[k.strip()] = v.strip()
    return out
def vm():
    d = {}
    for line in open("/proc/vmstat"):
        k, v = line.split()
        d[k] = int(v)
    return d
def psi():
    try:
        res = {}
        for line in open("/proc/pressure/memory"):
            kind, *fields = line.split()
            res[kind] = {f.split("=")[0]: float(f.split("=")[1]) for f in fields}
        return res
    except OSError:
        return None
mem = {k: int(v.split()[0]) for k, v in kv("/proc/meminfo").items() if v}
first = vm(); prev = first; active = 0; deltas = []
for _ in range(5):
    time.sleep(1)
    cur = vm()
    d = (cur.get("pswpin", 0) - prev.get("pswpin", 0),
         cur.get("pswpout", 0) - prev.get("pswpout", 0))
    deltas.append(d); active += any(d); prev = cur
print(json.dumps({
    "mem_total_kib": mem["MemTotal"], "mem_available_kib": mem["MemAvailable"],
    "swap_total_kib": mem["SwapTotal"], "swap_free_kib": mem["SwapFree"],
    "swap_active_seconds": active, "swap_page_deltas": deltas,
    "oom_kill": prev.get("oom_kill"), "psi": psi(),
}))
"""


def run(cmd: list[str], *, check: bool = True, timeout: float = 120) -> str:
    result = subprocess.run(  # noqa: S603 - fixed argv
        cmd, capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}... failed: {result.stderr.strip()[-500:]}")
    return result.stdout


def project_name(value: str) -> str:
    """argparse type: a valid Compose project name (lowercase letters, digits, '-', '_')."""
    if not _PROJECT_RE.match(value):
        raise argparse.ArgumentTypeError(
            f"invalid Compose project name {value!r}: use lowercase letters, digits, '-' and '_',"
            " starting with a letter or digit"
        )
    return value


class Terminated(Exception):
    """Raised from a SIGTERM/SIGHUP handler so `finally` cleanup still runs."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


@contextmanager
def terminating_signals_raise() -> Iterator[None]:
    def handler(signum: int, _frame: object) -> None:
        raise Terminated(signum)

    previous = {sig: signal.signal(sig, handler) for sig in _TERMINATING_SIGNALS}
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


@contextmanager
def signals_ignored() -> Iterator[None]:
    """Keep Ctrl+C/SIGTERM from aborting cleanup half-way."""
    sigs = (signal.SIGINT, *_TERMINATING_SIGNALS)
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in sigs}
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


class Measurement:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        # Set just BEFORE `up` is invoked (a failed or timed-out `up` may still have created
        # containers); only then does cleanup run. Never set with --skip-start.
        self.started = False
        self.cleanup_failed = False
        self.out = Path(args.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.compose = [
            "docker", "compose", "-f", str(args.compose_file), "--env-file", str(args.env_file),
            "-p", args.project, "--profile", "app",
        ]  # fmt: skip
        env = dict(
            line.split("=", 1)
            for line in Path(args.env_file).read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        )
        self.image_tag = env.get("NEXUS_IMAGE_TAG", "dev")
        self.api_url = f"http://127.0.0.1:{env.get('NEXUS_HOST_API_PORT', '8080')}"

    # ------------------------------------------------------------------ helpers
    def save(self, name: str, data: Any) -> None:
        text = data if isinstance(data, str) else json.dumps(data, indent=2)
        (self.out / name).write_text(text, encoding="utf-8")

    def host(self) -> dict[str, Any]:
        if self.args.proc_source == "host":
            raw = run([sys.executable, "-c", PROBE])
        else:
            raw = run(["docker", "run", "--rm", "--entrypoint", "python",
                       f"nexus-backend:{self.image_tag}", "-c", PROBE])  # fmt: skip
        return dict(json.loads(raw))

    def containers(self) -> list[str]:
        label = f"label=com.docker.compose.project={self.args.project}"
        return run(["docker", "ps", "-a", "--filter", label, "--format", "{{.ID}}"]).split()

    def container_memory(self) -> list[dict[str, Any]]:
        stats = [json.loads(line) for line in run(
            ["docker", "stats", "--no-stream", "--format", "{{json .}}", *self.running()]
        ).splitlines() if line.strip()]  # fmt: skip
        rows = []
        for s in stats:
            inspect = json.loads(run(["docker", "inspect", s["ID"]]))[0]
            limit = int(inspect["HostConfig"].get("Memory") or 0)
            used = _parse_size(s["MemUsage"].split("/")[0])
            rows.append(
                {
                    "service": inspect["Config"]["Labels"].get(
                        "com.docker.compose.service", s["Name"]
                    ),
                    "used_mib": round(used / MIB, 1),
                    "explicit_limit_mib": round(limit / MIB, 1) if limit else None,
                    "pct_of_limit": round(100 * used / limit, 1) if limit else None,
                }
            )
        return sorted(rows, key=lambda r: str(r["service"]))

    def running(self) -> list[str]:
        label = f"label=com.docker.compose.project={self.args.project}"
        return run(["docker", "ps", "--filter", label, "--format", "{{.ID}}"]).split()

    def readyz(self) -> tuple[int, float]:
        start = time.perf_counter()
        try:
            with urllib.request.urlopen(f"{self.api_url}/readyz", timeout=10) as resp:  # noqa: S310
                code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        except OSError:
            code = 0
        return code, time.perf_counter() - start

    def health_states(self) -> dict[str, str]:
        out = run([*self.compose, "ps", "--format", "json"], check=False)
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            parsed = json.loads(line)
            rows.extend(parsed if isinstance(parsed, list) else [parsed])
        return {r["Service"]: r.get("Health") or r.get("State", "") for r in rows}

    # ------------------------------------------------------------------ phases
    def record_environment(self) -> None:
        self.save("environment.json", {
            "uname": " ".join(platform.uname()),
            "cpus": os.cpu_count(),
            "docker": run(["docker", "version", "--format", "{{.Server.Version}}"]).strip(),
            "compose": run(["docker", "compose", "version", "--short"]).strip(),
            "proc_source": self.args.proc_source,
            "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })  # fmt: skip

    def execute(self) -> int:
        """Run the measurement; cleanup of a stack this run started always happens."""
        with terminating_signals_raise():
            try:
                return self._measure()
            finally:
                self.cleanup()

    def cleanup(self) -> None:
        """`down` (never -v) for the selected project, only if this run invoked `up`."""
        if not self.started:
            return
        manual = " ".join([*self.compose, "down"])
        if self.args.no_teardown:
            print(f"--no-teardown: project {self.args.project!r} left running; stop it with: "
                  f"{manual}", file=sys.stderr)  # fmt: skip
            return
        print(f"cleanup: stopping and removing containers of project {self.args.project!r} "
              "(volumes are kept)", file=sys.stderr)  # fmt: skip
        error = ""
        with signals_ignored():
            try:
                result = subprocess.run(  # noqa: S603 - fixed argv
                    [*self.compose, "down"], capture_output=True, text=True, timeout=300,
                    check=False, **_detached(),
                )  # fmt: skip
                if result.returncode != 0:
                    error = result.stderr.strip()[-500:] or f"exit {result.returncode}"
                elif left := self.containers():
                    error = f"{len(left)} container(s) of the project still exist"
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                error = str(exc)
        if error:
            self.cleanup_failed = True
            print(f"cleanup FAILED: {error}\nrun manually: {manual}", file=sys.stderr)

    def _measure(self) -> int:
        self.record_environment()
        if self.running() and not self.args.skip_start:
            print(f"project {self.args.project!r} already has running containers; stop it first "
                  "or pass --skip-start", file=sys.stderr)  # fmt: skip
            return 2
        baseline = self.host()
        self.save("host-baseline-before-stack.json", baseline)
        if not self.args.skip_start:
            t0 = time.monotonic()
            self.started = True
            run([*self.compose, "up", "-d", "--wait", "--wait-timeout", "300"], timeout=900)
            self.save("startup.json", {"up_wait_seconds": round(time.monotonic() - t0, 1)})
        oom_start = self.host()["oom_kill"]
        polls: list[dict[str, Any]] = []
        samples: list[dict[str, Any]] = []
        offsets = [int(x) for x in self.args.samples.split(",")]
        window_start = time.monotonic()
        next_poll = window_start
        while True:
            elapsed = time.monotonic() - window_start
            if offsets and elapsed >= offsets[0]:
                at = offsets.pop(0)
                sample = {"at_s": at, "host": self.host(), "containers": self.container_memory()}
                samples.append(sample)
                print(f"sample at {at}s: MemAvailable {_pct_available(sample['host']):.1f}%")
            if elapsed >= self.args.window:
                break
            if time.monotonic() >= next_poll:
                code, latency = self.readyz()
                polls.append({
                    "t_s": round(elapsed, 1),
                    "code": code,
                    "latency_s": round(latency, 4),
                    "health": self.health_states(),
                })  # fmt: skip
                next_poll += self.args.poll
            time.sleep(0.2)
        final = self.finish(oom_start)
        self.save("polls.json", polls)
        self.save("samples.json", samples)
        self.save("final.json", final)
        verdict, rows = evaluate(baseline, samples, polls, final)
        self.save("evaluation.json", {"verdict": verdict, "rows": rows})
        self.save("summary.md", render_summary(verdict, rows, baseline, samples, polls, final))
        print((self.out / "summary.md").read_text(encoding="utf-8"))
        return 1 if verdict == "FAIL" else 0

    def finish(self, oom_start: int | None) -> dict[str, Any]:
        containers = []
        for cid in self.containers():
            info = json.loads(run(["docker", "inspect", cid]))[0]
            containers.append({
                "service": info["Config"]["Labels"].get("com.docker.compose.service"),
                "status": info["State"]["Status"],
                "exit_code": info["State"]["ExitCode"],
                "restart_count": info["RestartCount"],
                "oom_killed": info["State"]["OOMKilled"],
            })  # fmt: skip
        ping_code = (
            "from nexus.worker import get_celery_app as g; a=g(); "
            "a.loader.import_default_modules(); "
            "print(a.tasks['nexus.system.ping'].delay(echo='baseline').get(timeout=30)['pong'])"
        )
        ping = subprocess.run(  # noqa: S603
            [*self.compose, "exec", "-T", "worker", "python", "-c", ping_code],
            capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
        host = self.host()
        oom_end = host["oom_kill"]
        return {
            "containers": sorted(containers, key=lambda c: str(c["service"])),
            "worker_ping_ok": ping.returncode == 0 and ping.stdout.strip() == "True",
            "kernel_oom_kills_during_window": (
                None if oom_start is None or oom_end is None else oom_end - oom_start
            ),
            "host_at_end": host,
        }


def _detached() -> dict[str, Any]:
    """Run cleanup outside the terminal's process group so Ctrl+C cannot abort `down`."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


# ---------------------------------------------------------------------- evaluation


def _parse_size(text: str) -> float:
    text = text.strip()
    units = {"KiB": 1024, "MiB": MIB, "GiB": 1024 * MIB, "kB": 1000, "MB": 1e6, "GB": 1e9, "B": 1}
    for unit, factor in units.items():
        if text.endswith(unit):
            return float(text[: -len(unit)]) * factor
    return float(text)


def _pct_available(host: dict[str, Any]) -> float:
    return 100.0 * host["mem_available_kib"] / host["mem_total_kib"]


def _swap_used_mib(host: dict[str, Any]) -> float:
    return (host["swap_total_kib"] - host["swap_free_kib"]) / 1024


def evaluate(
    baseline: dict[str, Any],
    samples: list[dict[str, Any]],
    polls: list[dict[str, Any]],
    final: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []

    def row(metric: str, value: str, status: str) -> None:
        rows.append({"metric": metric, "value": value, "status": status})

    hosts = [s["host"] for s in samples]
    if len(samples) != 3:
        row("Idle samples", f"{len(samples)} taken", "FAIL")
    lowest = min(_pct_available(h) for h in hosts) if hosts else 0.0
    row("Lowest MemAvailable (% of MemTotal)", f"{lowest:.1f}%",
        "FAIL" if lowest < MEM_AVAILABLE_FAIL_PCT else
        "WARN" if lowest < MEM_AVAILABLE_WARN_PCT else "PASS")  # fmt: skip
    worst_active = max((h["swap_active_seconds"] for h in hosts), default=0)
    row("Swap activity (max seconds with si/so > 0, of 5)", str(worst_active),
        "FAIL" if worst_active >= SWAP_ACTIVE_SECONDS_FAIL else
        "WARN" if worst_active > 0 else "PASS")  # fmt: skip
    growth = _swap_used_mib(hosts[-1]) - _swap_used_mib(hosts[0]) if len(hosts) >= 2 else 0.0
    row("Swap growth, sample 1 -> 3 (MiB)", f"{growth:.1f}",
        "FAIL" if growth > SWAP_GROWTH_FAIL_MIB else "WARN" if growth > 0 else "PASS")  # fmt: skip
    psis = [h["psi"] for h in hosts if h.get("psi")]
    if len(psis) != len(hosts) or not hosts:
        row("Memory pressure (PSI)", "unavailable (/proc/pressure/memory missing)", "UNAVAILABLE")
    else:
        some = max(p["some"]["avg60"] for p in psis)
        full = max(p.get("full", {}).get("avg60", 0.0) for p in psis)
        row("Memory pressure: max some/full avg60", f"{some:.2f} / {full:.2f}",
            "FAIL" if some > PSI_SOME_AVG60_FAIL or full > PSI_FULL_AVG60_FAIL else
            "WARN" if some > PSI_SOME_AVG60_WARN else "PASS")  # fmt: skip
    ooms = final["kernel_oom_kills_during_window"]
    row("Kernel OOM kills during window (/proc/vmstat oom_kill)",
        "unavailable" if ooms is None else str(ooms),
        "UNAVAILABLE" if ooms is None else "FAIL" if ooms > 0 else "PASS")  # fmt: skip
    bad = [c["service"] for c in final["containers"] if c["oom_killed"] or c["restart_count"] > 0]
    row("Container OOM kills or restarts", ", ".join(map(str, bad)) or "none",
        "FAIL" if bad else "PASS")  # fmt: skip
    near = sorted({
        str(c["service"]) for s in samples for c in s["containers"]
        if c["pct_of_limit"] is not None and c["pct_of_limit"] > LIMIT_USAGE_WARN_PCT
    })  # fmt: skip
    row("Usage > 80% of an explicit limit", ", ".join(near) or "none", "WARN" if near else "PASS")
    non200 = [p for p in polls if p["code"] != 200]
    latencies = sorted(p["latency_s"] for p in polls if p["code"] == 200)
    median = statistics.median(latencies) if latencies else float("nan")
    p95 = latencies[max(0, round(0.95 * len(latencies)) - 1)] if latencies else float("nan")
    row("/readyz non-200 responses", f"{len(non200)} of {len(polls)}", "FAIL" if non200 else "PASS")
    slow = median > READYZ_LATENCY_WARN_S or p95 > READYZ_LATENCY_WARN_S
    row("/readyz latency median / p95 (s)", f"{median:.3f} / {p95:.3f}", "WARN" if slow else "PASS")
    row("Worker ping at end", "ok" if final["worker_ping_ok"] else "failed",
        "PASS" if final["worker_ping_ok"] else "FAIL")  # fmt: skip
    statuses = {r["status"] for r in rows}
    verdict = "FAIL" if "FAIL" in statuses else "PASS"
    return verdict, rows


def render_summary(
    verdict: str,
    rows: list[dict[str, Any]],
    baseline: dict[str, Any],
    samples: list[dict[str, Any]],
    polls: list[dict[str, Any]],
    final: dict[str, Any],
) -> str:
    lines = [f"## Verdict: {verdict}", "", "| Metric | Value | Result |", "|---|---|---|"]
    lines += [f"| {r['metric']} | {r['value']} | {r['status']} |" for r in rows]
    lines += ["", "### Host memory", "", "| Point | MemTotal MiB | MemAvailable MiB (%) | "
              "Swap used MiB | PSI some/full avg60 |", "|---|---|---|---|---|"]  # fmt: skip
    for label, h in [("before stack", baseline)] + [(f"{s['at_s']}s", s["host"]) for s in samples]:
        psi = h.get("psi")
        psi_txt = (
            f"{psi['some']['avg60']:.2f} / {psi.get('full', {}).get('avg60', 0):.2f}"
            if psi
            else "n/a"
        )
        lines.append(
            f"| {label} | {h['mem_total_kib'] // 1024} | {h['mem_available_kib'] // 1024} "
            f"({_pct_available(h):.1f}%) | {_swap_used_mib(h):.0f} | {psi_txt} |"
        )
    lines += ["", "### Container memory (observed usage; explicit limits reported separately)", ""]
    header = "| Service | Explicit limit MiB | " + " | ".join(
        f"Used @ {s['at_s']}s MiB" for s in samples
    )
    lines += [header + " |", "|---|---|" + "---|" * len(samples)]
    services = sorted({str(c["service"]) for s in samples for c in s["containers"]})
    for svc in services:
        cells, limit = [], None
        for s in samples:
            match = next((c for c in s["containers"] if c["service"] == svc), None)
            cells.append(f"{match['used_mib']}" if match else "-")
            limit = (match or {}).get("explicit_limit_mib", limit)
        lines.append(f"| {svc} | {limit if limit else 'none'} | " + " | ".join(cells) + " |")
    totals = [sum(c["used_mib"] for c in s["containers"]) for s in samples]
    lines.append("| **total** | | " + " | ".join(f"**{t:.0f}**" for t in totals) + " |")
    lines += ["", f"Polls: {len(polls)}; containers at end: "
              + ", ".join(f"{c['service']}={c['status']}(restarts {c['restart_count']})"
                          for c in final["containers"])]  # fmt: skip
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    parser.add_argument(
        "--compose-file", default=str(ROOT / "deploy" / "compose" / "docker-compose.yml")
    )
    parser.add_argument("--project", type=project_name, default=DEFAULT_PROJECT,
                        help=f"Compose project for every command ({DEFAULT_PROJECT})")  # fmt: skip
    parser.add_argument("--out", required=True)
    parser.add_argument("--window", type=int, default=900, help="stability window seconds (900)")
    parser.add_argument("--poll", type=int, default=10, help="/readyz poll interval seconds (10)")
    parser.add_argument("--samples", default="300,600,900", help="idle sample offsets (s)")
    parser.add_argument("--proc-source", choices=["host", "docker"],
                        default="host" if platform.system() == "Linux" else "docker")  # fmt: skip
    parser.add_argument(
        "--skip-start", action="store_true", help="measure an already-running stack"
    )
    parser.add_argument("--no-teardown", action="store_true")
    args = parser.parse_args()
    try:
        measurement = Measurement(args)
    except (OSError, ValueError) as exc:  # unreadable env file / output dir; nothing started
        print(f"could not run: {exc}", file=sys.stderr)
        return 2
    try:
        code = measurement.execute()
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        code = 130
    except Terminated as exc:
        print(str(exc), file=sys.stderr)
        code = 128 + exc.signum
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError, KeyError) as exc:
        print(f"could not run: {exc}", file=sys.stderr)
        code = 2
    return 3 if measurement.cleanup_failed else code


if __name__ == "__main__":
    raise SystemExit(main())
