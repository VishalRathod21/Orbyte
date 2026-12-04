"""The evaluation run task (Phase 8, ADR-0047).

Routed to the ``agents`` queue: like agent runs, an evaluation searches documents (query
embeddings) and calls the local model, so it runs on the agent-worker, the only worker besides the
ingest-worker allowed to embed. Runs under ``task.evaluation``; resumable (cases already scored
are skipped), so redelivery continues instead of starting over.

Bounded batches (Milestone 2). One delivery used to score the whole run: a 500-case run took 99
minutes, RabbitMQ closed the channel at its 30-minute ``consumer_timeout`` and the worker took no
other message for the remaining 69. Now:

* ``evals.run`` (published by the API, key ``eval:<run>``, unchanged) starts the run, chooses the
  batch size (``NEXUS_EVAL_BATCH_CASES``, lowered for slow model routes; see
  ``executor.batch_size``) and scores the first batch;
* while cases remain, each batch publishes the next one, ``evals.batch`` (``start``, ``size``),
  with the key ``eval:<run>:<start>``. No principal can publish it; only this module does, for
  the running task's own tenant;
* a batch is the cases at positions ``start .. start + size - 1``. The partition is fixed for the
  run, so a redelivered or duplicated batch covers exactly the same cases and publishes exactly
  the same successor. Two different batches of one run never score the same case;
* progress is durable as the result rows (``UNIQUE (run_id, case_id)``); a batch skips cases
  already scored, so a crash loses at most the case in progress;
* one chain per run: a batch publishes at most one successor, and only after its own cases are
  scored, so a run never has more than one batch (plus duplicates of it) queued;
* cancellation is checked before every case: the next batch of a cancelled run does nothing;
* a batch's final failure (retries exhausted, non-transient error, its successor could not be
  published) records ``failed`` on the run instead of leaving it ``running``.

Differences from the ingestion range chain (ADR-0038): no checkpoint column or attempt counter
(the result rows are the checkpoint, and a run is never retried in place: a new run is a new id),
and the next batch goes to the tail of the same ``agents`` queue, so queued agent runs are served
between two batches of a long evaluation.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Coroutine
from typing import Any, Final

from celery import Celery, current_app

from nexus.core.logging import get_logger
from nexus.core.security.principal import Principal
from nexus.core.tenancy import SystemPurpose
from nexus.core.tracing import task_headers
from nexus.modules.agents.runner import RunnerSettings
from nexus.modules.dispatch.recovery import Republish
from nexus.modules.documents.retrieval import ChunkRetriever
from nexus.modules.evaluations.executor import EvaluationExecutor
from nexus.tasks.base import worker_container
from nexus.tasks.dispatch import republish
from nexus.tasks.documents import process_embedder, process_gateway
from nexus.tasks.tenancy import (
    TenantTaskContext,
    TenantTaskRejected,
    TransientTaskError,
    _is_transient,
    enqueue_tenant_task,
    tenant_task,
)

EVAL_TASK: Final = "nexus.tenant.evals.run"
EVAL_BATCH_TASK: Final = "nexus.tenant.evals.batch"
# Milestone 5: published only by the task reconciler for a running evaluation whose next batch
# message was lost; it re-publishes exactly that batch (or the first one).
EVAL_RECOVER_TASK: Final = "nexus.tenant.evals.recover"
# The first batch's lock: kept at the pre-batching 2 h, so during an upgrade a redelivered
# message keeps waiting for an old worker still scoring a whole run in one delivery.
EVAL_LOCK_SECONDS: Final = 7200
# A batch is bounded to ~20 minutes (executor.BATCH_BUDGET_SECONDS); 30 minutes of lock waits.
EVAL_BATCH_LOCK_SECONDS: Final = 1800
MAX_RETRIES: Final = 3
MAX_POSITION: Final = 100_000
MAX_BATCH_CASES: Final = 25

log = get_logger(__name__)

_executors: dict[int, EvaluationExecutor] = {}
_lock = threading.Lock()


def _run_id(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise TenantTaskRejected("invalid_run_id")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise TenantTaskRejected("invalid_run_id") from None
    if str(parsed) != value:
        raise TenantTaskRejected("invalid_run_id")
    return parsed


def _position(value: object, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise TenantTaskRejected("invalid_batch")
    return value


def process_executor(container: Any) -> EvaluationExecutor:
    with _lock:
        executor = _executors.get(id(container))
        if executor is None:
            settings = container.settings
            embedder = process_embedder(settings)
            retriever = (
                ChunkRetriever(container.db, container.vectors, embedder)
                if embedder is not None and container.vectors is not None
                else None
            )
            executor = EvaluationExecutor(
                process_gateway(container),
                retriever,
                RunnerSettings(
                    default_model=settings.rag_model_alias, min_score=settings.rag_min_score,
                    second_hop=settings.rag_second_hop, lexical=settings.rag_lexical,
                    temperature=settings.rag_temperature,
                ),
                context_max_chars=settings.rag_context_max_chars,
                max_output_tokens=settings.rag_max_output_tokens,
            )  # fmt: skip
            _executors[id(container)] = executor
        return executor


@tenant_task(
    name=EVAL_TASK,
    purpose=SystemPurpose.TASK_EVALUATION,
    enqueue_permission="evals:write",
    max_retries=MAX_RETRIES,
    lock_ttl_seconds=EVAL_LOCK_SECONDS,
    leased=True,  # F1 fix: a crashed worker's evaluation is continued by its redelivery
)
async def run_evaluation(ctx: TenantTaskContext, run_id: str) -> dict[str, Any]:
    """Start (or continue) one evaluation run of the task's tenant: its first batch."""
    parsed = _run_id(run_id)
    container = await worker_container()
    executor = process_executor(container)

    async def first_batch() -> dict[str, Any]:
        started = await executor.begin(ctx.transaction, parsed, container.settings.eval_batch_cases)
        if started.get("status") != "running":
            return started
        size = int(started["batch_size"])
        result = await executor.run_batch(ctx.transaction, ctx.database_context, parsed, 1, size)
        return {**result, "size": size}

    return await _batch(ctx, executor, parsed, first_batch)


@tenant_task(
    name=EVAL_BATCH_TASK,
    purpose=SystemPurpose.TASK_EVALUATION,
    enqueue_permission=None,  # published only by the evaluation chain, never by a principal
    max_retries=MAX_RETRIES,
    lock_ttl_seconds=EVAL_BATCH_LOCK_SECONDS,
    leased=True,  # a crashed worker's batch is resumed by its redelivery once the lease lapses
)
async def run_evaluation_batch(
    ctx: TenantTaskContext, run_id: str, start: int, size: int
) -> dict[str, Any]:
    """Score one batch of an evaluation run of the task's tenant (Milestone 2)."""
    parsed = _run_id(run_id)
    first = _position(start, low=2, high=MAX_POSITION)
    cases = _position(size, low=1, high=MAX_BATCH_CASES)
    executor = process_executor(await worker_container())

    async def batch() -> dict[str, Any]:
        result = await executor.run_batch(
            ctx.transaction, ctx.database_context, parsed, first, cases
        )
        return {**result, "size": cases}

    return await _batch(ctx, executor, parsed, batch)


async def _batch(
    ctx: TenantTaskContext, executor: EvaluationExecutor, run_id: uuid.UUID,
    body: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
) -> dict[str, Any]:  # fmt: skip
    """Run one batch, publish its successor, and record a final failure on the run."""
    retries_left = ctx.attempt < MAX_RETRIES
    try:
        result = await body()
        if result.get("status") == "continued":
            await _publish_next(ctx, run_id, int(result["next_start"]), int(result["size"]))
    except TenantTaskRejected:
        raise
    except Exception as exc:
        transient = _is_transient(exc)
        if transient and retries_left:
            raise TransientTaskError(type(exc).__name__) from None
        code = "evaluation_continue_failed" if isinstance(exc, _PublishFailedError) else (
            "evaluation_batch_failed")  # fmt: skip
        await _record_failure(ctx, executor, run_id, code)
        log.warning("evaluation_batch_failed", error_code=code, attempt=ctx.attempt,
                    exc_type=type(exc).__name__)  # fmt: skip
        if transient or isinstance(exc, _PublishFailedError):
            return {"status": "failed", "error_code": code}
        raise
    # Counts and states only: never questions or answers.
    log.info("evaluation_batch_finished", status=result.get("status"),
             next_start=result.get("next_start"), scored=result.get("scored"),
             size=result.get("size"))  # fmt: skip
    return result


@tenant_task(
    name=EVAL_RECOVER_TASK,
    purpose=SystemPurpose.TASK_EVALUATION,
    enqueue_permission=None,  # published only by the task reconciler, never by a principal
    max_retries=MAX_RETRIES,
    lock_ttl_seconds=300,
)
async def recover_evaluation(ctx: TenantTaskContext, run_id: str) -> dict[str, Any]:
    """Re-publish the batch a stranded evaluation run is waiting for (Milestone 5).

    The batch keeps its original idempotency key (``eval:<run>`` for the first batch,
    ``eval:<run>:<start>`` for the others), so it never runs beside a live delivery of the same
    batch; its cases already scored are skipped."""
    parsed = _run_id(run_id)
    container = await worker_container()
    executor = process_executor(container)
    started = await executor.begin(ctx.transaction, parsed, container.settings.eval_batch_cases)
    if started.get("status") != "running":
        return started
    size = int(started["batch_size"])
    start = await executor.next_start(ctx.transaction, parsed, size)
    if start == 1:
        plan = Republish(EVAL_TASK, ctx.tenant_id, f"eval:{parsed}", {"run_id": str(parsed)})
    else:
        plan = Republish(EVAL_BATCH_TASK, ctx.tenant_id, f"eval:{parsed}:{start}",
                         {"run_id": str(parsed), "start": start, "size": size})  # fmt: skip
    try:
        await republish(current_app._get_current_object(), container.redis, plan)
    except Exception as exc:
        log.warning("evaluation_recover_publish_failed", exc_type=type(exc).__name__)
        raise TransientTaskError("evaluation_recover_publish_failed") from None
    log.info("evaluation_recovered", start=start, size=size)
    return {"status": "republished", "start": start, "size": size}


class _PublishFailedError(TransientTaskError):
    """The next batch could not be published (the broker stayed unavailable)."""


async def _publish_next(ctx: TenantTaskContext, run_id: uuid.UUID, start: int, size: int) -> None:
    """Publish the run's next batch for the running task's own tenant.

    Through the app executing this task (Celery's current app is thread-local, captured here).
    The broker is retried briefly; if it stays unavailable the batch is retried, finds its cases
    scored and publishes again (same key, so a successor published twice runs once)."""
    app = current_app._get_current_object()
    kwargs: dict[str, Any] = {
        "tenant_id": str(ctx.tenant_id), "run_id": str(run_id), "start": start, "size": size,
        "idempotency_key": f"eval:{run_id}:{start}",
    }  # fmt: skip
    try:
        await asyncio.to_thread(
            app.send_task,
            EVAL_BATCH_TASK,
            kwargs=kwargs,
            headers=task_headers(),
            ignore_result=True,
            retry=True,
            retry_policy={"max_retries": 3, "interval_start": 0, "interval_step": 1,
                          "interval_max": 2},
        )  # fmt: skip
    except Exception as exc:
        log.warning("evaluation_batch_publish_failed", exc_type=type(exc).__name__)
        raise _PublishFailedError("evaluation_batch_publish_failed") from None


async def _record_failure(
    ctx: TenantTaskContext, executor: EvaluationExecutor, run_id: uuid.UUID, code: str
) -> None:
    try:
        await executor.fail(ctx.transaction, run_id, code)
    except Exception as exc:  # the original failure stays the one reported
        log.error("evaluation_failure_not_recorded", exc_type=type(exc).__name__)


class CeleryEvaluationDispatcher:
    def __init__(self, celery_app: Celery) -> None:
        self._app = celery_app

    async def __call__(self, principal: Principal, run_id: uuid.UUID) -> None:
        await asyncio.to_thread(
            enqueue_tenant_task, run_evaluation, principal, celery_app=self._app,
            idempotency_key=f"eval:{run_id}", run_id=str(run_id),
        )  # fmt: skip
