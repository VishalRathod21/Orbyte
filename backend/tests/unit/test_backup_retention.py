"""Milestone 4.1: the 30-day backup retention of deploy/backup/nexus_backup.py (offline)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "backup" / "nexus_backup.py"
NOW = datetime(2026, 11, 30, 2, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("nexus_backup", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["nexus_backup"] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def _backup(
    directory: Path, days_ago: float, *, verified: bool = True, corrupt: bool = False
) -> str:
    stamp = (NOW - timedelta(days=days_ago)).strftime("%Y%m%dT%H%M%SZ")
    dump = directory / f"nexus-{stamp}.dump"
    dump.write_bytes(f"PGDMP {stamp}".encode())
    checksum = hashlib.sha256(dump.read_bytes()).hexdigest()
    (directory / f"nexus-{stamp}.sha256").write_text(f"{checksum}  {dump.name}\n")
    manifest = {"sha256": "0" * 64 if corrupt else checksum, "verified": verified}
    (directory / f"nexus-{stamp}.json").write_text(json.dumps(manifest))
    return stamp


def _left(directory: Path) -> set[str]:
    return {p.name.split(".")[0].removeprefix("nexus-") for p in directory.iterdir()}


def test_backups_older_than_30_days_age_out(tool: ModuleType, tmp_path: Path) -> None:
    old = [_backup(tmp_path, d) for d in (45, 31, 30.01)]
    kept = [_backup(tmp_path, d) for d in (29.9, 7, 0)]
    (tmp_path / "unrelated.dump").write_text("not ours")
    removed = tool.prune(tmp_path, dry_run=False, now=NOW)
    assert len(removed) == 9  # three sets of dump, checksum and manifest
    assert _left(tmp_path) == {*kept, "unrelated"}
    assert not set(old) & _left(tmp_path)


def test_a_dry_run_deletes_nothing(tool: ModuleType, tmp_path: Path) -> None:
    _backup(tmp_path, 40)
    _backup(tmp_path, 1)
    assert len(tool.prune(tmp_path, dry_run=True, now=NOW)) == 3
    assert len(list(tmp_path.iterdir())) == 6


def test_the_last_good_backup_is_never_pruned(tool: ModuleType, tmp_path: Path) -> None:
    """The backup job has been failing for weeks: every new backup is unverified or corrupt."""
    good = _backup(tmp_path, 40)
    _backup(tmp_path, 10, verified=False)
    _backup(tmp_path, 2, corrupt=True)
    tool.prune(tmp_path, dry_run=False, now=NOW)
    assert good in _left(tmp_path)


def test_nothing_is_pruned_without_any_verified_backup(tool: ModuleType, tmp_path: Path) -> None:
    for days in (60, 50):
        _backup(tmp_path, days, verified=False)
    assert tool.prune(tmp_path, dry_run=False, now=NOW) == []


def test_old_unverified_sets_go_once_a_newer_good_one_exists(
    tool: ModuleType, tmp_path: Path
) -> None:
    broken = _backup(tmp_path, 35, corrupt=True)
    good = _backup(tmp_path, 3)
    tool.prune(tmp_path, dry_run=False, now=NOW)
    assert _left(tmp_path) == {good}
    assert broken not in _left(tmp_path)


def test_create_and_verify_need_the_compose_command(tool: ModuleType) -> None:
    with pytest.raises(SystemExit):
        tool.main(["create", "--dir", "x"])
