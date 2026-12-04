"""``nexus retention ...`` (Milestone 4.1): operator entry points.

Purge-role commands (``NEXUS_PURGE_DATABASE_URL``, role ``nexus_purge``; plus the usual object
storage and Qdrant settings, admin key, for document purges):

* ``status``: what each workspace has scheduled and due (counts only; changes nothing);
* ``sweep``: one full sweep with purges run inline, then a ledger export;
* ``flush-ledger``: write queued deletion events to the ledger bucket now;
* ``replay``: after a restore, BEFORE the API serves traffic: re-apply the ledger, then sweep;
* ``erase-user``: pseudonymise a person who is no longer a member anywhere.

Legal holds use migration credentials (``NEXUS_DATABASE_MIGRATION_URL``) instead, so the purge role
can never place or lift one.
"""

from __future__ import annotations

import dataclasses
import json
import os
import socket
import uuid
from datetime import datetime
from typing import Any

from nexus.core.config import MigrationSettings, Settings
from nexus.core.container import Container
from nexus.core.migration_db import migration_connection
from nexus.core.purge_db import create_purge_database
from nexus.core.storage import S3ObjectStorage
from nexus.modules.retention import holds
from nexus.modules.retention.erasure import UserEraser
from nexus.modules.retention.ledger import LedgerReplayer, LedgerWriter
from nexus.modules.retention.purger import DocumentPurger
from nexus.modules.retention.sweep import RetentionSweeper


def cli_process(operator: str) -> str:
    host = "".join(c for c in socket.gethostname() if c.isalnum() or c in ".-")[:40] or "host"
    login = "".join(c for c in operator if c.isalnum() or c in "._-")[:32] or "operator"
    return f"retention-cli@{host}:{login}:{os.getpid()}"


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=str)


async def run_purge_command(
    command: str, settings: Settings, *, operator: str, tenant: uuid.UUID | None = None,
    since: datetime | None = None, user: uuid.UUID | None = None,
) -> str:  # fmt: skip
    db = create_purge_database(settings)
    process = cli_process(operator)
    try:
        await db.verify()
        ledger = S3ObjectStorage.ledger_from_settings(settings)  # its own store and identity
        if command == "erase-user":
            assert user is not None  # noqa: S101 - required by the parser
            async with ledger:
                return _dump(await UserEraser(db, ledger=ledger, process=process).erase(user))
        container = await Container.create(settings)
        try:
            await ledger.open()
            purger = DocumentPurger(
                db, container.storage, container.vectors, ledger=ledger, process=process
            )
            sweeper = RetentionSweeper(
                db, ledger=ledger, process=process, batch_size=settings.retention_batch_size,
                csrf_secret=settings.csrf_secret.get_secret_value(), purger=purger,
            )  # fmt: skip
            writer = LedgerWriter(db, ledger)
            if command == "status":
                return _dump(await sweeper.report())
            if command == "flush-ledger":
                return _dump({"events": await writer.flush()})
            if command == "replay":
                # After a restore, before traffic: re-apply, purge what is due again, then record
                # the re-applied events in the ledger as well.
                replayed = await LedgerReplayer(db, ledger, process=process).replay(since=since)
                swept = await sweeper.sweep()
                flushed = await writer.flush()
                return _dump(
                    {"replay": replayed.as_dict(), "sweep": swept.as_dict(), "ledger": flushed}
                )
            # sweep
            swept = await sweeper.sweep(tenant=tenant)
            return _dump({"sweep": swept.as_dict(), "ledger": await writer.flush()})
        finally:
            await ledger.close()
            await container.aclose()
    finally:
        await db.dispose()


async def run_hold_command(
    command: str, settings: MigrationSettings, *, operator: str,
    tenant: uuid.UUID | None = None, scope: str | None = None,
    document: uuid.UUID | None = None, user: uuid.UUID | None = None,
    reason: str | None = None, hold_id: uuid.UUID | None = None, include_released: bool = False,
) -> str:  # fmt: skip
    async with migration_connection(settings) as conn:
        if command == "place":
            if tenant is None or scope is None or reason is None:
                raise holds.LegalHoldError("--tenant, --scope and --reason are required")
            placed = await holds.place(
                conn, tenant_id=tenant, scope=scope, reason=reason, operator=operator,
                document_id=document, user_id=user,
            )  # fmt: skip
            return f"Placed legal hold {placed}."
        if command == "release":
            if hold_id is None or reason is None:
                raise holds.LegalHoldError("--id and --reason are required")
            released = await holds.release(conn, hold_id, reason=reason, operator=operator)
            return f"Released legal hold {hold_id}." if released else "No active hold with that id."
        rows = await holds.list_holds(conn, tenant_id=tenant, include_released=include_released)
        return _dump([dataclasses.asdict(row) for row in rows])
