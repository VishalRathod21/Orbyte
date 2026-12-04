"""The agent run task (Phase 5, ADR-0044).

Runs on the ``agents`` queue, consumed only by the dedicated agent-worker: the one worker shape
besides the ingest-worker that may load the embedding model (agent runs search documents). The
task runs under ``task.agent_run``: tenant-confined by RLS, no user, model calls only through the
gateway's system path (local, standard-tier routes).

Delivery is at least once. The framework's idempotency key (``run:<id>``) prevents two deliveries
running at the same time; the run's own state machine makes a later delivery harmless (a finished
run is skipped, a running one resumes from its checkpoint).

F1 fix: both tasks are ``leased``. The lock is a lease the executing worker renews; if that worker
crashes, the lease expires within ``NEXUS_TASK_LOCK_LEASE_SECONDS`` and the redelivered message
takes over and resumes the run from its checkpoint (before the fix it gave up after ~14 s and the
run stayed ``running``). An approved tool call is marked executed before it is sent, so a resumed
delivery never sends it twice.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any, Final

from celery import Celery

from nexus.core.logging import get_logger
from nexus.core.security.principal import Principal
from nexus.core.tenancy import SystemPurpose
from nexus.modules.agents.runner import AgentRunner, RunInfrastructureError, RunnerSettings
from nexus.modules.audit.service import AuditService
from nexus.modules.documents.retrieval import ChunkRetriever
from nexus.modules.tools.registry import new_client as new_tool_client
from nexus.modules.tools.servers import load_servers_file
from nexus.tasks.base import worker_container
from nexus.tasks.documents import process_embedder, process_gateway
from nexus.tasks.tenancy import (
    TenantTaskContext,
    TenantTaskRejected,
    TransientTaskError,
    enqueue_tenant_task,
    tenant_task,
)

log = get_logger(__name__)

RUN_TASK: Final = "nexus.tenant.agents.run"
# Phase 7: continue a run after an approval decision (published by the deciding approver).
RESUME_TASK: Final = "nexus.tenant.agents.resume"
# Longer than the longest run (900 s) plus the time to claim and finish it. With the leased lock
# (F1 fix) this is how long a duplicate delivery keeps waiting for a live holder, not the TTL.
RUN_LOCK_SECONDS: Final = 1200

_runners: dict[int, AgentRunner] = {}
_runners_lock = threading.Lock()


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


def process_runner(container: Any) -> AgentRunner:
    """This worker's runner: the shared gateway, and a retriever when this process may embed."""
    with _runners_lock:
        runner = _runners.get(id(container))
        if runner is None:
            settings = container.settings
            embedder = process_embedder(settings)
            retriever = (
                ChunkRetriever(container.db, container.vectors, embedder)
                if embedder is not None and container.vectors is not None
                else None
            )
            runner = AgentRunner(
                process_gateway(container),
                retriever,
                RunnerSettings(
                    default_model=settings.rag_model_alias,
                    min_score=settings.rag_min_score,
                    second_hop=settings.rag_second_hop,
                    lexical=settings.rag_lexical,
                    temperature=settings.rag_temperature,
                ),
                approval_ttl_seconds=settings.agent_approval_ttl_seconds,
                # Phase 6: the same operator servers file as the api.
                servers=load_servers_file(settings.mcp_servers_file, deployed=settings.is_deployed),
                client=new_tool_client(),
                audit=AuditService(container.db),  # Milestone 2.2: unknown tool outcomes
            )
            _runners[id(container)] = runner
        return runner


@tenant_task(
    name=RUN_TASK,
    purpose=SystemPurpose.TASK_AGENT_RUN,
    enqueue_permission="agents:run",
    max_retries=3,
    lock_ttl_seconds=RUN_LOCK_SECONDS,
    leased=True,
)
async def run_agent(ctx: TenantTaskContext, run_id: str) -> dict[str, Any]:
    """Execute (or resume) one agent run of the task's tenant."""
    return await _execute_run(ctx, run_id)


async def _execute_run(ctx: TenantTaskContext, run_id: str) -> dict[str, Any]:
    parsed = _run_id(run_id)
    container = await worker_container()
    runner = process_runner(container)
    try:
        return await runner.run(ctx.transaction, ctx.database_context, parsed)
    except RunInfrastructureError as exc:
        # Retried with backoff; the next attempt resumes from the last checkpoint.
        raise TransientTaskError(str(exc)) from None


@tenant_task(
    name=RESUME_TASK,
    purpose=SystemPurpose.TASK_AGENT_RUN,
    enqueue_permission="approvals:decide",
    max_retries=3,
    lock_ttl_seconds=RUN_LOCK_SECONDS,
    leased=True,
)
async def resume_agent_run(ctx: TenantTaskContext, run_id: str) -> dict[str, Any]:
    """Continue a run after its approval was decided (the same execution as ``run``)."""
    return await _execute_run(ctx, run_id)


class CeleryApprovalResumer:
    """Publishes the resume of a run from the API, as the approver who decided."""

    def __init__(self, celery_app: Celery) -> None:
        self._app = celery_app

    async def __call__(
        self, principal: Principal, run_id: uuid.UUID, approval_id: uuid.UUID
    ) -> None:
        await asyncio.to_thread(
            enqueue_tenant_task,
            resume_agent_run,
            principal,
            celery_app=self._app,
            idempotency_key=f"resume:{approval_id}",
            run_id=str(run_id),
        )


class CeleryAgentDispatcher:
    """Publishes agent runs from the API through the API's own Celery app."""

    def __init__(self, celery_app: Celery) -> None:
        self._app = celery_app

    async def __call__(self, principal: Principal, run_id: uuid.UUID) -> None:
        await asyncio.to_thread(
            enqueue_tenant_task,
            run_agent,
            principal,
            celery_app=self._app,
            idempotency_key=f"run:{run_id}",
            run_id=str(run_id),
        )
