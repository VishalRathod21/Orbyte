"""The durable schedule (Milestone 5): what is due lives in the database, not in beat.

Beat (one container) only publishes a tick every ``NEXUS_SCHEDULER_TICK_SECONDS``. Each tick:

1. calls ``nexus_schedule_claim`` (platform context): job definitions are synced from the
   deployment's settings, runs whose lease lapsed are ended (``lost``: never started;
   ``abandoned``: started, past the job's maximum runtime), and due jobs are claimed under
   ``FOR UPDATE SKIP LOCKED``, with a partial unique index allowing one active run per job.
   Catch-up after downtime is bounded: one run, however many intervals were missed
   (``catch_up`` on the run, ``missed_runs`` on the job);
2. publishes each claimed run's task with its ``schedule_run_id`` and marks it ``published``.
   A publish that fails leaves the run ``claimed``: its dispatch lease lapses, it becomes
   ``lost``, and a later tick claims the job again.

A job task first marks its run ``running`` (only possible within the dispatch lease, from
``claimed`` or ``published``): a duplicate message, or the late message of a run already ended as
``lost``, gets ``false`` and does nothing. It then marks the run ``succeeded`` or ``failed``.

Duplicate ticks (two beats, a redelivered tick) are harmless: the claim gives each due job to one
of them. A tick lost in the broker is replaced by the next one.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.tenancy import TenantDatabase
from nexus.modules.dispatch import repository as repo
from nexus.modules.dispatch.recovery import platform_context

log = get_logger(__name__)

_ERROR_RE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}$")


@dataclass(frozen=True, slots=True)
class JobSpec:
    name: str
    task: str
    interval_seconds: int
    max_runtime_seconds: int

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "task": self.task, "interval_seconds": self.interval_seconds,
                "max_runtime_seconds": self.max_runtime_seconds}  # fmt: skip


PublishRun = Callable[[repo.ClaimedRun], Awaitable[None]]


def error_name(exc: BaseException) -> str:
    """A run's error column: the exception class name only (never a message)."""
    name = type(exc).__name__
    return name if _ERROR_RE.match(name) else "Error"


class Scheduler:
    def __init__(self, db: TenantDatabase, *, owner: str, dispatch_lease: int) -> None:
        self.db = db
        self.owner = owner[:200] or "scheduler"
        self.dispatch_lease = dispatch_lease

    async def tick(self, jobs: list[JobSpec], publish: PublishRun) -> dict[str, Any]:
        async with self.db.scoped(platform_context()) as session:
            claimed = await repo.schedule_claim(
                session, [j.as_dict() for j in jobs], owner=self.owner, lease=self.dispatch_lease
            )
        published, failed = [], []
        for run in claimed:
            try:
                await publish(run)
            except Exception as exc:
                # Left `claimed`: the lease lapses, the run is `lost`, a later tick re-claims.
                log.warning("scheduled_job_publish_failed", job=run.job,
                            exc_type=type(exc).__name__)  # fmt: skip
                failed.append(run.job)
                continue
            async with self.db.scoped(platform_context()) as session:
                await repo.schedule_mark(session, run.run_id, "published")
            published.append(run.job)
            log.info("scheduled_job_published", job=run.job, run_id=str(run.run_id),
                     catch_up=run.catch_up)  # fmt: skip
        return {"published": published, "publish_failed": failed}

    async def start(self, run_id: uuid.UUID) -> bool:
        """Mark the run running; False: a duplicate or superseded message (do nothing)."""
        async with self.db.scoped(platform_context()) as session:
            return await repo.schedule_mark(session, run_id, "running")

    async def finish(self, run_id: uuid.UUID, *, error: BaseException | None = None) -> bool:
        async with self.db.scoped(platform_context()) as session:
            return await repo.schedule_mark(
                session, run_id, "failed" if error is not None else "succeeded",
                error_name(error) if error is not None else None,
            )  # fmt: skip

    async def status(self) -> list[dict[str, Any]]:
        async with self.db.scoped(platform_context()) as session:
            return await repo.schedule_status(session)
