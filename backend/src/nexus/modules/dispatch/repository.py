"""SQL of the task reconciler and the durable schedule (migration 0029).

Platform-context calls (``SYSTEM_DISPATCH``: nil tenant, no user) reach only the 0029 definer
functions. Everything else runs in one workspace's context under RLS.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession

KINDS: Final = ("agent_queued", "agent_stale", "eval_queued", "eval_stale", "doc_pending",
                "doc_stale")  # fmt: skip


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    tenant_id: uuid.UUID
    target_id: uuid.UUID
    fingerprint: str
    since: datetime


@dataclass(frozen=True, slots=True)
class RecoveryRow:
    fingerprint: str
    attempts: int
    total_attempts: int
    next_attempt_at: datetime
    terminal_at: datetime | None
    resolved_at: datetime | None
    now: datetime


@dataclass(frozen=True, slots=True)
class ClaimedRun:
    run_id: uuid.UUID
    job: str
    task: str
    catch_up: int


# ---------------------------------------------------------------------------- platform context

_SCAN = text(
    "SELECT kind, tenant_id, target_id, fingerprint, since FROM nexus_recovery_scan("
    ":limit, :agent_queued, :agent_stale, :eval_queued, :eval_stale, :doc_pending, :doc_stale)"
)
_RESOLVE = text("SELECT nexus_recovery_resolve()")
_CLAIM = text(
    "SELECT run_id, job, task, catch_up FROM "
    "nexus_schedule_claim(CAST(:jobs AS jsonb), :owner, :lease)"
)
_MARK = text("SELECT nexus_schedule_mark(:run, :status, :error)")
_STATUS = text("SELECT * FROM nexus_schedule_status()")


async def scan(session: AsyncSession, *, limit: int, thresholds: dict[str, int]) -> list[Candidate]:
    rows = (await session.execute(_SCAN, {"limit": limit, **thresholds})).all()
    return [Candidate(r.kind, r.tenant_id, r.target_id, r.fingerprint, r.since) for r in rows]


async def resolve(session: AsyncSession) -> int:
    return int((await session.execute(_RESOLVE)).scalar_one())


async def schedule_claim(
    session: AsyncSession, jobs: list[dict[str, Any]], *, owner: str, lease: int
) -> list[ClaimedRun]:
    rows = (
        await session.execute(_CLAIM, {"jobs": json.dumps(jobs), "owner": owner, "lease": lease})
    ).all()
    return [ClaimedRun(r.run_id, r.job, r.task, r.catch_up) for r in rows]


async def schedule_mark(
    session: AsyncSession, run_id: uuid.UUID, status: str, error: str | None = None
) -> bool:
    result = await session.execute(_MARK, {"run": run_id, "status": status, "error": error})
    return bool(result.scalar_one())


async def schedule_status(session: AsyncSession) -> list[dict[str, Any]]:
    return [dict(r) for r in (await session.execute(_STATUS)).mappings().all()]


# ---------------------------------------------------------------------------- workspace context

_TENANT_ACTIVE = text("SELECT status = 'active' FROM tenants WHERE id = nexus_ctx_tenant()")
_LOCK_TARGET: Final = {
    "agent": text(
        "SELECT checkpoint FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() AND id = :id "
        "FOR UPDATE"
    ),
    "eval": text(
        "SELECT 1 FROM eval_runs WHERE tenant_id = nexus_ctx_tenant() AND id = :id FOR UPDATE"
    ),
    "doc": text(
        "SELECT attempts FROM document_ingestions WHERE tenant_id = nexus_ctx_tenant() "
        "AND document_id = :id FOR UPDATE"
    ),
}
_STATE = text("SELECT nexus_recovery_state(nexus_ctx_tenant(), :kind, :id)")
_ENSURE = text(
    "INSERT INTO task_recovery (tenant_id, kind, target_id, fingerprint, next_attempt_at) "
    "VALUES (nexus_ctx_tenant(), :kind, :id, :fp, clock_timestamp()) ON CONFLICT DO NOTHING"
)
_LOCK_RECOVERY = text(
    "SELECT fingerprint, attempts, total_attempts, next_attempt_at, terminal_at, resolved_at, "
    "clock_timestamp() AS now FROM task_recovery "
    "WHERE tenant_id = nexus_ctx_tenant() AND kind = :kind AND target_id = :id FOR UPDATE"
)
_UPDATE_RECOVERY = text(
    "UPDATE task_recovery SET fingerprint = :fp, attempts = :attempts, "
    "total_attempts = :total, "
    "deferrals = deferrals + CAST(:deferred AS integer), "
    "last_attempt_at = CASE WHEN CAST(:counted AS boolean) THEN clock_timestamp() "
    "ELSE last_attempt_at END, "
    "next_attempt_at = clock_timestamp() + make_interval(secs => CAST(:delay AS integer)), "
    "last_outcome = :outcome, "
    "terminal_at = CASE WHEN CAST(:terminal AS boolean) THEN clock_timestamp() END, "
    "resolved_at = NULL, "
    "updated_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND kind = :kind AND target_id = :id"
)
_PUBLISH_FAILED = text(
    "UPDATE task_recovery SET attempts = greatest(attempts - 1, 0), "
    "total_attempts = greatest(total_attempts - 1, 0), last_outcome = 'publish_failed', "
    "next_attempt_at = clock_timestamp() + make_interval(secs => CAST(:delay AS integer)), "
    "updated_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND kind = :kind AND target_id = :id "
    "AND fingerprint = :fp AND terminal_at IS NULL"
)
_DECIDED_APPROVAL = text(
    "SELECT status FROM approval_requests WHERE tenant_id = nexus_ctx_tenant() AND id = :id "
    "AND run_id = :run"
)
_UNRESOLVED_CALLS = text(
    "SELECT id, tool_name FROM approval_requests WHERE tenant_id = nexus_ctx_tenant() "
    "AND run_id = :run AND executed AND outcome IS NULL ORDER BY id FOR UPDATE"
)
_PENDING_TO_PROCESSING = text(
    "UPDATE document_ingestions SET status = 'processing' WHERE tenant_id = nexus_ctx_tenant() "
    "AND document_id = :id AND status = 'pending'"
)


async def tenant_active(session: AsyncSession) -> bool:
    return bool((await session.execute(_TENANT_ACTIVE)).scalar_one_or_none())


async def lock_target(session: AsyncSession, kind: str, target_id: uuid.UUID) -> Any:
    """Lock the domain row (always before the recovery row: one lock order for everyone)."""
    return (await session.execute(_LOCK_TARGET[kind.split("_", 1)[0]], {"id": target_id})).first()


async def state(session: AsyncSession, kind: str, target_id: uuid.UUID) -> str | None:
    value = (await session.execute(_STATE, {"kind": kind, "id": target_id})).scalar_one()
    return str(value) if value is not None else None


async def lock_recovery(
    session: AsyncSession, kind: str, target_id: uuid.UUID, fingerprint: str
) -> RecoveryRow:
    await session.execute(_ENSURE, {"kind": kind, "id": target_id, "fp": fingerprint})
    r = (await session.execute(_LOCK_RECOVERY, {"kind": kind, "id": target_id})).one()
    return RecoveryRow(r.fingerprint, r.attempts, r.total_attempts, r.next_attempt_at,
                       r.terminal_at, r.resolved_at, r.now)  # fmt: skip


async def update_recovery(
    session: AsyncSession, kind: str, target_id: uuid.UUID, *, fingerprint: str, attempts: int,
    total: int, delay: int, outcome: str, counted: bool, deferred: bool = False,
    terminal: bool = False,
) -> None:  # fmt: skip
    await session.execute(_UPDATE_RECOVERY, {
        "kind": kind, "id": target_id, "fp": fingerprint, "attempts": attempts, "total": total,
        "delay": delay, "outcome": outcome, "counted": counted, "deferred": int(deferred),
        "terminal": terminal,
    })  # fmt: skip


async def publish_failed(
    session: AsyncSession, kind: str, target_id: uuid.UUID, fingerprint: str, *, delay: int
) -> None:
    """The broker refused the re-publication: the attempt does not count toward the budget."""
    await session.execute(
        _PUBLISH_FAILED, {"kind": kind, "id": target_id, "fp": fingerprint, "delay": delay}
    )


async def approval_status(
    session: AsyncSession, run_id: uuid.UUID, approval_id: uuid.UUID
) -> str | None:
    value = (
        await session.execute(_DECIDED_APPROVAL, {"id": approval_id, "run": run_id})
    ).scalar_one_or_none()
    return str(value) if value is not None else None


async def unresolved_calls(session: AsyncSession, run_id: uuid.UUID) -> list[tuple[uuid.UUID, str]]:
    """Claimed (``executed``) calls of the run with no outcome recorded (M2.2)."""
    rows = (await session.execute(_UNRESOLVED_CALLS, {"run": run_id})).all()
    return [(r.id, r.tool_name) for r in rows]


async def pending_to_processing(session: AsyncSession, document_id: uuid.UUID) -> bool:
    result: Any = await session.execute(_PENDING_TO_PROCESSING, {"id": document_id})
    return bool(result.rowcount)
