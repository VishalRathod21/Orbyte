"""Milestone 7.3 (Phase 6): the rules of deploy/ops/nexus_ops_check.py (offline, no Docker)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "ops" / "nexus_ops_check.py"
NOW = datetime(2026, 12, 5, 2, 0, tzinfo=UTC)
LONG_RUNNING = (
    "web", "postgres", "redis", "rabbitmq", "seaweedfs", "qdrant", "api", "worker", "ingest-worker",
    "agent-worker", "agent-resume-worker", "retention-worker", "ollama",
)  # fmt: skip


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("nexus_ops_check", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["nexus_ops_check"] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def healthy(tool: ModuleType, **changes: Any) -> Any:
    """A snapshot of a healthy public-demo stack, with selected parts replaced."""
    services: dict[str, dict[str, Any]] = {
        name: {"state": "running", "health": "healthy", "exit_code": 0, "restarts": 0,
               "oom": False, "memory_percent": 40.0}
        for name in LONG_RUNNING
    }  # fmt: skip
    services["beat"] = {
        "state": "running",
        "health": "",
        "exit_code": 0,
        "restarts": 0,
        "oom": False,
    }
    services["migrate"] = {"state": "exited", "health": "", "exit_code": 0}
    services["seaweedfs-init"] = {"state": "exited", "health": "", "exit_code": 0}
    snap = tool.Snapshot(
        services=services,
        queues=dict.fromkeys(tool.WORK_QUEUES, (0, 1)) | {"dlq.ingest": (0, 0)},
        readyz=(200, "ready"),
        newest_verified_backup_age_hours=3.0,
        backup_dir_checked=True,
        disk_free={"/": (60.0, 300.0)},
    )
    for key, value in changes.items():
        setattr(snap, key, value)
    return snap


def codes(tool: ModuleType, snap: Any) -> list[tuple[str, str]]:
    return [(f.level, f.code) for f in tool.evaluate(snap)]


def test_a_healthy_stack_has_no_findings(tool: ModuleType) -> None:
    snap = healthy(tool)
    assert tool.evaluate(snap) == []
    assert tool.exit_code([]) == 0
    # Finished one-off jobs and a scheduler without a health check are not findings.
    assert snap.services["migrate"]["state"] == "exited"
    assert snap.services["beat"]["health"] == ""


@pytest.mark.parametrize(
    ("percent", "expected"),
    [
        (84.9, []),
        (85.0, [("warning", "memory_high")]),
        (94.9, [("warning", "memory_high")]),
        (95.0, [("critical", "memory_at_limit")]),
        (100.0, [("critical", "memory_at_limit")]),
    ],
)
def test_api_memory_near_its_limit_is_reported(
    tool: ModuleType, percent: float, expected: list[tuple[str, str]]
) -> None:
    # The api at its limit freezes for seconds (Milestone 7, 15.16 Phase 5): warn early.
    snap = healthy(tool)
    snap.services["api"]["memory_percent"] = percent
    assert codes(tool, snap) == expected


def test_stopped_unhealthy_killed_and_restarted_services(tool: ModuleType) -> None:
    snap = healthy(tool)
    snap.services["worker"]["state"] = "exited"
    snap.services["qdrant"]["health"] = "unhealthy"
    snap.services["api"]["oom"] = True
    snap.services["ollama"]["restarts"] = 2
    snap.services["migrate"]["exit_code"] = 1
    assert sorted(codes(tool, snap)) == [
        ("critical", "job_failed"),
        ("critical", "not_running"),
        ("critical", "oom_killed"),
        ("critical", "unhealthy"),
        ("warning", "restarted"),
    ]
    assert tool.exit_code(tool.evaluate(snap)) == 2


def test_queues_without_a_consumer_backlogs_and_dead_letters(tool: ModuleType) -> None:
    queues = dict.fromkeys(tool.WORK_QUEUES, (0, 1))
    queues |= {"agents": (3, 0), "ingest": (101, 1), "default": (100, 1), "dlq.agents": (2, 0)}
    assert sorted(codes(tool, healthy(tool, queues=queues))) == [
        ("critical", "queue_without_consumer"),
        ("warning", "dead_letters"),
        ("warning", "queue_backlog"),
    ]
    assert codes(tool, healthy(tool, queues=None)) == [("critical", "queues_unreadable")]
    del queues["retention"]
    assert ("warning", "queue_missing") in codes(tool, healthy(tool, queues=queues))


def test_readiness_backup_and_disk(tool: ModuleType) -> None:
    assert codes(tool, healthy(tool, readyz=(503, "not_ready"))) == [("critical", "not_ready")]
    assert codes(tool, healthy(tool, readyz=None)) == [("critical", "readyz_unreadable")]
    assert codes(tool, healthy(tool, newest_verified_backup_age_hours=27.0)) == [
        ("warning", "backup_old")
    ]
    assert codes(tool, healthy(tool, newest_verified_backup_age_hours=None)) == [
        ("critical", "no_verified_backup")
    ]
    # Without --backup-dir the backup is not judged at all.
    snap = healthy(tool, newest_verified_backup_age_hours=None, backup_dir_checked=False)
    assert tool.evaluate(snap) == []
    assert codes(tool, healthy(tool, services={})) == [("critical", "no_services")]


@pytest.mark.parametrize(
    ("percent", "gib", "expected"),
    [
        (9.0, 40.0, [("warning", "disk_low")]),
        (4.0, 15.0, [("critical", "disk_almost_full")]),
        (30.0, 1.5, [("critical", "disk_almost_full")]),  # tiny disk: the floor alone
        # Found on the workstation (Milestone 7.3): a 7.4 TB disk, 6 % = 438 GiB free. Not low.
        (5.9, 438.5, []),
        (4.0, 30.0, [("warning", "disk_low")]),  # under 5 % but 30 GiB left: a warning only
        (9.0, 60.0, []),
    ],
)
def test_disk_space_needs_both_a_low_percentage_and_a_low_amount(
    tool: ModuleType, percent: float, gib: float, expected: list[tuple[str, str]]
) -> None:
    assert codes(tool, healthy(tool, disk_free={"/": (percent, gib)})) == expected
    assert tool.exit_code(tool.evaluate(healthy(tool, disk_free={"/": (9.0, 40.0)}))) == 1


def test_compose_ps_is_read_in_both_output_formats(tool: ModuleType) -> None:
    rows = [
        {"Service": "api", "State": "running", "Health": "healthy", "ExitCode": 0, "ID": "abc"},
        {"Service": "migrate", "State": "exited", "Health": "", "ExitCode": 0, "ID": "def"},
    ]
    assert tool.parse_ps(json.dumps(rows)) == rows  # one array (Compose 2.20 and earlier)
    assert tool.parse_ps("\n".join(json.dumps(r) for r in rows) + "\n") == rows  # one per line
    assert tool.parse_ps("") == []
    text = "default\t0\t1\nagents 12 0\nTimeout: 60.0 seconds ...\ndlq.ingest 0 0\n"
    assert tool.parse_queues(text) == {"default": (0, 1), "agents": (12, 0), "dlq.ingest": (0, 0)}


def test_only_a_verified_backup_with_its_dump_counts(tool: ModuleType, tmp_path: Path) -> None:
    def backup(age_hours: float, *, verified: bool, dump: bool = True) -> None:
        stamp = (NOW - timedelta(hours=age_hours)).strftime("%Y%m%dT%H%M%SZ")
        (tmp_path / f"nexus-{stamp}.json").write_text(json.dumps({"verified": verified}))
        if dump:
            (tmp_path / f"nexus-{stamp}.dump").write_bytes(b"x")

    assert tool.newest_verified_backup_age_hours(tmp_path, NOW) is None
    backup(50, verified=True)
    backup(2, verified=False)  # a failed run must not hide that the last good one is old
    backup(1, verified=True, dump=False)  # a manifest without its dump is not a backup
    (tmp_path / "nexus-garbage.json").write_text("{not json")
    age = tool.newest_verified_backup_age_hours(tmp_path, NOW)
    assert age == pytest.approx(50.0)
    backup(5, verified=True)
    assert tool.newest_verified_backup_age_hours(tmp_path, NOW) == pytest.approx(5.0)


def test_the_command_line_needs_a_compose_command(
    tool: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        tool.main(["--json"])
    assert raised.value.code == 2
    assert "compose command" in capsys.readouterr().err
