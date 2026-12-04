"""Retention tasks (Milestone 4.1), consumed ONLY by the retention-worker (``--queues=retention``).

* ``nexus.retention.sweep`` (a scheduled job, every ``NEXUS_RETENTION_SWEEP_INTERVAL_SECONDS``):
  reconciles the document purge schedule, publishes one purge per due document, expires the other
  classes and exports the deletion ledger.
* ``nexus.retention.purge_document``: purges one document (vectors, bytes, rows) or records why it
  could not, then flushes the deletion ledger. Every purge first writes its intent to the ledger
  and reads it back; with the ledger unavailable nothing is deleted (``ledger_unavailable``).
* ``nexus.retention.flush_ledger`` (a scheduled job, every
  ``NEXUS_RETENTION_LEDGER_FLUSH_INTERVAL_SECONDS``): drains the ledger outbox into the dedicated
  ledger bucket.

Milestone 5: both scheduled jobs come from the durable schedule (``nexus.tasks.dispatch``) with a
``schedule_run_id``; the run record is kept with the app role (the retention-worker's ordinary
database connection), never the purge role. Without a run id (the legacy beat schedule, the CLI)
they run as before.

Both run on the purge role's engine (``NEXUS_PURGE_DATABASE_URL``, role ``nexus_purge``). A worker
without that setting refuses them: an ordinary worker can never purge, even if a message reached it.

Delivery: ``acks_late`` and redelivery on worker loss apply as for every task; both tasks are
idempotent. The schedule table, not the broker, is the record of what is due: a lost message is
published again by the next sweep; a duplicate finds the row locked ("busy") or completed.
"""

from __future__ import annotations

import asyncio
import os
import socket
import uuid
import weakref
from dataclasses import dataclass
from typing import Any, Final

from celery import current_app

from nexus.core.async_runner import runner
from nexus.core.logging import get_logger
from nexus.core.purge_db import PurgeDatabase, create_purge_database
from nexus.core.storage import S3ObjectStorage
from nexus.modules.retention.ledger import LedgerWriter
from nexus.modules.retention.purger import DocumentPurger
from nexus.modules.retention.sweep import RetentionSweeper
from nexus.tasks.base import _current_settings, async_task, worker_container
from nexus.tasks.dispatch import run_scheduled

log = get_logger(__name__)

SWEEP_TASK: Final = "nexus.retention.sweep"
PURGE_TASK: Final = "nexus.retention.purge_document"
FLUSH_TASK: Final = "nexus.retention.flush_ledger"


def process_name() -> str:
    """Who purged: host and pid (the purge log's ``process``)."""
    host = "".join(c for c in socket.gethostname() if c.isalnum() or c in ".-")[:64] or "host"
    return f"retention-worker@{host}:{os.getpid()}"


@dataclass(frozen=True, slots=True)
class _Runtime:
    db: PurgeDatabase
    purger: DocumentPurger
    sweeper: RetentionSweeper
    writer: LedgerWriter


_runtimes: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Runtime] = (
    weakref.WeakKeyDictionary()
)


async def _publish(tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
    app = current_app._get_current_object()
    await asyncio.to_thread(
        app.send_task, PURGE_TASK,
        kwargs={"tenant_id": str(tenant_id), "document_id": str(document_id)},
        ignore_result=True, retry=True,
        retry_policy={"max_retries": 3, "interval_start": 0, "interval_step": 1, "interval_max": 2},
    )  # fmt: skip


async def _runtime() -> _Runtime:
    loop = asyncio.get_running_loop()
    existing = _runtimes.get(loop)
    if existing is not None:
        return existing
    settings = _current_settings()
    container = await worker_container(settings)
    db = create_purge_database(settings)  # refuses without NEXUS_PURGE_DATABASE_URL
    await db.verify()  # ... and unless it really is nexus_purge
    runner.add_shutdown_callback(db.dispose)
    process = process_name()
    # The ledger's own store and identity: refuses the document bucket or its credentials, and in
    # staging/production also the document storage endpoint (an independent failure domain).
    ledger = S3ObjectStorage.ledger_from_settings(settings)
    await ledger.open()
    runner.add_shutdown_callback(ledger.close)
    purger = DocumentPurger(
        db, container.storage, container.vectors, ledger=ledger, process=process
    )
    sweeper = RetentionSweeper(
        db, ledger=ledger, process=process, batch_size=settings.retention_batch_size,
        csrf_secret=settings.csrf_secret.get_secret_value(), publish=_publish,
    )  # fmt: skip
    rt = _Runtime(db, purger, sweeper, LedgerWriter(db, ledger))
    _runtimes[loop] = rt
    return rt


@async_task(name=SWEEP_TASK)
async def sweep(schedule_run_id: str | None = None) -> dict[str, Any]:
    async def body() -> dict[str, Any]:
        rt = await _runtime()
        report = await rt.sweeper.sweep()
        ledger: dict[str, Any]
        try:
            ledger = {"events": await rt.writer.flush()}
        except Exception as exc:  # the events stay queued; the next flush writes them
            log.error("retention_ledger_flush_failed", error=type(exc).__name__)
            ledger = {"error": type(exc).__name__}
        return {**report.as_dict(), "ledger": ledger}

    return await run_scheduled(schedule_run_id, body)


@async_task(name=PURGE_TASK)
async def purge_document(tenant_id: str, document_id: str) -> dict[str, Any]:
    rt = await _runtime()
    outcome = await rt.purger.purge(uuid.UUID(str(tenant_id)), uuid.UUID(str(document_id)))
    flushed: int | str
    try:
        flushed = await rt.writer.flush()  # the purge's ledger event, seconds after its commit
    except Exception as exc:  # stays queued for the next flush
        log.error("retention_ledger_flush_failed", error=type(exc).__name__)
        flushed = type(exc).__name__
    return {"status": outcome.status, "error_code": outcome.error_code, "ledger": flushed}


@async_task(name=FLUSH_TASK)
async def flush_ledger(schedule_run_id: str | None = None) -> dict[str, Any]:
    async def body() -> dict[str, Any]:
        rt = await _runtime()
        return {"events": await rt.writer.flush()}

    return await run_scheduled(schedule_run_id, body)
