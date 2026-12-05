"""Nexus PostgreSQL backups with 30-day retention (Milestone 4.1). Standard library only.

    python deploy/backup/nexus_backup.py create --dir /var/backups/nexus -- \
        docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env \
        --env-file deploy/compose/prod.env
    python deploy/backup/nexus_backup.py verify /var/backups/nexus/nexus-20261130T020000Z.dump -- \
        docker compose -f ... --env-file ...
    python deploy/backup/nexus_backup.py prune --dir /var/backups/nexus [--dry-run]

``create`` runs ``pg_dump -Fc`` as the PostgreSQL superuser inside the ``postgres`` service (forced
row-level security hides every row from any other role), writes ``nexus-<UTC time>.dump`` atomically
with a ``.sha256`` and a ``.json`` manifest (time, size, checksum, migration revision), then
verifies it (``pg_restore --list`` reads the whole archive). A backup that fails verification is
deleted, never kept as if it were good.

``prune`` deletes backup sets older than the retention period (30 days, the approved policy), but
only when a newer *verified* backup exists, and it never deletes the newest verified backup, so a
broken backup job can never prune away the last good copy. It touches only files named like
``nexus-YYYYMMDDTHHMMSSZ.{dump,sha256,json}`` in the directory it is given.

Retention of deleted data: a backup taken before a deletion still contains the deleted data until
it ages out. Restoring one must be followed by ``nexus retention replay`` before the API serves
traffic (deploy/backup/README.md). This tool does not, and cannot, remove one document from an
existing backup.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

RETENTION_DAYS = 30
NAME = re.compile(r"^nexus-(\d{8}T\d{6}Z)\.(dump|sha256|json)$")
STAMP = "%Y%m%dT%H%M%SZ"


@dataclass(frozen=True)
class BackupSet:
    stamp: datetime
    files: tuple[Path, ...]
    verified: bool

    @property
    def dump(self) -> Path:
        return next(f for f in self.files if f.suffix == ".dump")


def scan(directory: Path) -> list[BackupSet]:
    """Backup sets in ``directory``, oldest first.

    Verified = the manifest says so and the checksum matches.
    """
    groups: dict[str, list[Path]] = {}
    for path in directory.iterdir():
        match = NAME.match(path.name)
        if match and path.is_file():
            groups.setdefault(match.group(1), []).append(path)
    sets = []
    for stamp, files in groups.items():
        when = datetime.strptime(stamp, STAMP).replace(tzinfo=UTC)
        sets.append(BackupSet(when, tuple(sorted(files)), _verified(directory, stamp)))
    return sorted(sets, key=lambda s: s.stamp)


def _verified(directory: Path, stamp: str) -> bool:
    dump = directory / f"nexus-{stamp}.dump"
    manifest = directory / f"nexus-{stamp}.json"
    if not dump.is_file() or not manifest.is_file():
        return False
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(data.get("verified")) and data.get("sha256") == _sha256(dump)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def plan_prune(
    sets: list[BackupSet], now: datetime, keep_days: int = RETENTION_DAYS
) -> list[BackupSet]:
    """The sets to delete: older than ``keep_days``, never the newest verified set, and only when a
    newer verified set exists (so the last good backup always survives)."""
    verified = [s for s in sets if s.verified]
    if not verified:
        return []
    newest_good = verified[-1]
    cutoff = now - timedelta(days=keep_days)
    return [
        s for s in sets if s.stamp < cutoff and s is not newest_good and s.stamp < newest_good.stamp
    ]


def _run(compose: list[str], *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(  # noqa: S603 - the operator's own compose command
        [*compose, "exec", "-T", "postgres", *args], input=stdin, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise SystemExit(f"{args[0]} failed: {result.stderr.decode(errors='replace')[-2000:]}")
    return result.stdout


def verify(compose: list[str], dump: Path) -> int:
    listing = _run(compose, "pg_restore", "--list", stdin=dump.read_bytes())
    entries = [
        line
        for line in listing.decode(errors="replace").splitlines()
        if line and not line.startswith(";")
    ]
    if not entries:
        raise SystemExit(f"{dump.name}: the archive lists no entries")
    return len(entries)


def create(compose: list[str], directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime(STAMP)
    final = directory / f"nexus-{stamp}.dump"
    partial = directory / f".nexus-{stamp}.dump.partial"
    data = _run(compose, "pg_dump", "-U", "postgres", "-d", "nexus", "-Fc")
    partial.write_bytes(data)
    revision = _run(compose, "psql", "-U", "postgres", "-d", "nexus", "-At", "-c",
                    "SELECT version_num FROM alembic_version").decode().strip()  # fmt: skip
    try:
        entries = verify(compose, partial)
    except SystemExit:
        partial.unlink(missing_ok=True)
        raise
    os.replace(partial, final)
    checksum = _sha256(final)
    (directory / f"nexus-{stamp}.sha256").write_text(
        f"{checksum}  {final.name}\n", encoding="utf-8"
    )
    manifest = {
        "created_at": datetime.strptime(stamp, STAMP).replace(tzinfo=UTC).isoformat(),
        "size_bytes": final.stat().st_size, "sha256": checksum, "alembic_revision": revision,
        "entries": entries, "verified": True, "retention_days": RETENTION_DAYS,
    }  # fmt: skip
    (directory / f"nexus-{stamp}.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return final


def prune(directory: Path, *, dry_run: bool, now: datetime | None = None) -> list[Path]:
    doomed = plan_prune(scan(directory), now or datetime.now(UTC))
    removed: list[Path] = []
    for backup in doomed:
        for path in backup.files:
            if not dry_run:
                path.unlink()
            removed.append(path)
    return removed


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    compose: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, compose = argv[:cut], argv[cut + 1 :]
    parser = argparse.ArgumentParser(prog="nexus_backup")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create")
    c.add_argument("--dir", type=Path, required=True)
    v = sub.add_parser("verify")
    v.add_argument("dump", type=Path)
    p = sub.add_parser("prune")
    p.add_argument("--dir", type=Path, required=True)
    p.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.command in {"create", "verify"} and not compose:
        parser.error(
            "give the compose command after --, e.g. -- docker compose -f ... --env-file ..."
        )
    if args.command == "create":
        print(f"created and verified {create(compose, args.dir)}")
    elif args.command == "verify":
        print(f"{args.dump.name}: {verify(compose, args.dump)} archive entries")
    else:
        removed = prune(args.dir, dry_run=args.dry_run)
        verb = "would delete" if args.dry_run else "deleted"
        print(f"{verb} {len(removed)} file(s)" + "".join(f"\n  {p.name}" for p in removed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
