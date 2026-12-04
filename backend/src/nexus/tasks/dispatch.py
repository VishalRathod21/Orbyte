"""The scheduler tick, the task reconciler job, and recovery re-publication (Milestone 5).

* ``nexus.system.scheduler_tick`` (beat, every ``NEXUS_SCHEDULER_TICK_SECONDS``, general worker):
  claims due jobs from the database schedule and publishes them (``modules.dispatch.schedule``).
* ``nexus.system.recover_tasks`` (a scheduled job, general worker): one reconciler pass
  (``modules.dispatch.recovery``).

**Re-publication** (:func:`republish`) sends the original task with the original idempotency key,
so the re-publication and any late original share one leased lock and never run concurrently. It
first removes that key's ``done`` marker: the database says the work is unfinished (that is why it
is being recovered), so a marker left by an earlier delivery of the same key (for example
``run:<id>`` from before the run paused for an approval) must not swallow the recovery. This never
weakens a guarantee: the marker only short-cuts duplicates for 24 h, and every recovered body is
idempotent by its database state machine (a claimed tool call is never sent twice: M2.2).
"""

from __future__ import annotations

import asyncio
import os
import socket
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Final

from celery import Celery, current_app

from nexus.core.config import Settings
from nexus.core.logging import get_logger
from nexus.core.tracing import task_headers
from nexus.modules.dispatch import repository as dispatch_repo
from nexus.modules.dispatch.recovery import (
    QueueDepth,
    RecoveryPolicy,
    Republish,
    TaskReconciler,
)
from nexus.modules.dispatch.schedule import JobSpec, Scheduler
from nexus.tasks.base import _current_settings, async_task, worker_container

log = get_logger(__name__)

TICK_TASK: Final = "nexus.system.scheduler_tick"
RECOVER_TASK: Final = "nexus.system.recover_tasks"
RETENTION_SWEEP_TASK: Final = "nexus.retention.sweep"
RETENTION_FLUSH_TASK: Final = "nexus.retention.flush_ledger"
# Tenant tasks the reconciler may re-publish (anything else is refused).
RECOVERABLE_TASKS: Final = frozenset({
    "nexus.tenant.agents.run", "nexus.tenant.agents.resume", "nexus.tenant.evals.run",
    "nexus.tenant.evals.batch", "nexus.tenant.evals.recover", "nexus.tenant.documents.ingest",
})  # fmt: skip
_RETRY_POLICY: Final = {"max_retries": 2, "interval_start": 0, "interval_step": 0.5,
                        "interval_max": 1}  # fmt: skip


def process_owner() -> str:
    host = "".join(c for c in socket.gethostname() if c.isalnum() or c in ".-")[:64] or "host"
    return f"{host}:{os.getpid()}"


def job_specs(settings: Settings) -> list[JobSpec]:
    """The deployment's scheduled jobs (an interval of 0 leaves a job out: it is disabled)."""
    configured = (
        ("retention-sweep", RETENTION_SWEEP_TASK, settings.retention_sweep_interval_seconds, 3000),
        ("retention-ledger-flush", RETENTION_FLUSH_TASK,
         settings.retention_ledger_flush_interval_seconds, 600),
        ("task-recovery", RECOVER_TASK, settings.task_recovery_interval_seconds, 600),
    )  # fmt: skip
    return [
        JobSpec(name, task, max(interval, 5), runtime)
        for name, task, interval, runtime in configured
        if interval > 0
    ]


def done_key(tenant_id: uuid.UUID, task: str, key: str) -> str:
    """The tenant-task framework's completion marker (tasks.tenancy._run_once)."""
    return f"nexus:tt:{tenant_id}:{task}:{key}:done"


async def republish(app: Celery, redis: Any, plan: Republish) -> None:
    """Publish a recovered tenant task (original name, routing and idempotency key)."""
    if plan.task not in RECOVERABLE_TASKS:
        raise ValueError(f"{plan.task} is not recoverable")
    kwargs: dict[str, Any] = {"tenant_id": str(plan.tenant_id), **plan.payload}
    if plan.idempotency_key is not None:
        await redis.delete(done_key(plan.tenant_id, plan.task, plan.idempotency_key))
        kwargs["idempotency_key"] = plan.idempotency_key
    await asyncio.to_thread(
        app.send_task, plan.task, kwargs=kwargs, headers=task_headers(), ignore_result=True,
        retry=True, retry_policy=_RETRY_POLICY,
    )  # fmt: skip


def queue_of(app: Celery, task: str) -> str:
    route = app.amqp.router.route({}, task)
    queue = route.get("queue")
    return str(getattr(queue, "name", queue) or app.conf.task_default_queue)


def queue_depth(app: Celery, task: str) -> QueueDepth:
    """Ready messages and consumers of the task's queue (a passive declare: nothing changes)."""
    with app.connection_for_read() as conn:
        _, messages, consumers = conn.default_channel.queue_declare(
            queue=queue_of(app, task), passive=True
        )
    return QueueDepth(int(messages), int(consumers))


def reconciler(app: Celery, container: Any, settings: Settings) -> TaskReconciler:
    async def publish(plan: Republish) -> None:
        await republish(app, container.redis, plan)

    async def backlog(task: str) -> QueueDepth | None:
        return await asyncio.to_thread(queue_depth, app, task)

    return TaskReconciler(
        container.db, publish=publish, backlog=backlog,
        policy=RecoveryPolicy.from_settings(settings),
    )  # fmt: skip


async def run_scheduled(
    schedule_run_id: str | None, body: Callable[[], Awaitable[dict[str, Any]]]
) -> dict[str, Any]:
    """Run a scheduled job's body inside its run record (or directly, without a run id)."""
    if schedule_run_id is None:
        return await body()
    try:
        run_id = uuid.UUID(str(schedule_run_id))
    except ValueError:
        log.warning("scheduled_job_invalid_run_id")
        return {"status": "skipped", "reason": "invalid_run_id"}
    settings = _current_settings()
    container = await worker_container(settings)
    scheduler = Scheduler(container.db, owner=process_owner(),
                          dispatch_lease=settings.scheduler_dispatch_lease_seconds)  # fmt: skip
    if not await scheduler.start(run_id):
        log.info("scheduled_job_superseded", run_id=str(run_id))
        return {"status": "skipped", "reason": "superseded"}
    try:
        result = await body()
    except Exception as exc:
        try:
            await scheduler.finish(run_id, error=exc)
        except Exception as record_exc:  # the lease lapses: the run ends `abandoned`
            log.error("scheduled_job_record_failed", exc_type=type(record_exc).__name__)
        raise
    if not await scheduler.finish(run_id):
        log.warning("scheduled_job_finished_late", run_id=str(run_id))  # abandoned meanwhile
    return result


@async_task(name=TICK_TASK)
async def scheduler_tick() -> dict[str, Any]:
    settings = _current_settings()
    container = await worker_container(settings)
    app = current_app._get_current_object()
    scheduler = Scheduler(container.db, owner=process_owner(),
                          dispatch_lease=settings.scheduler_dispatch_lease_seconds)  # fmt: skip

    async def publish(run: dispatch_repo.ClaimedRun) -> None:
        await asyncio.to_thread(
            app.send_task, run.task, kwargs={"schedule_run_id": str(run.run_id)},
            ignore_result=True, retry=True, retry_policy=_RETRY_POLICY,
            expires=float(settings.scheduler_dispatch_lease_seconds),
        )  # fmt: skip

    return await scheduler.tick(job_specs(settings), publish)


@async_task(name=RECOVER_TASK)
async def recover_tasks(schedule_run_id: str | None = None) -> dict[str, Any]:
    settings = _current_settings()
    container = await worker_container(settings)
    app = current_app._get_current_object()

    async def body() -> dict[str, Any]:
        return (await reconciler(app, container, settings).run()).as_dict()

    return await run_scheduled(schedule_run_id, body)
