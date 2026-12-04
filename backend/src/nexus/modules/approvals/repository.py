"""Approval requests (migration 0025). Tenant-confined by RLS; every query also filters on
``nexus_ctx_tenant()`` (ADR-0011). The trigger enforces the lifecycle and that the person who
started a run never decides its approvals."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession

_SELECT = (
    "SELECT a.id, a.run_id, a.tool_id, a.tool_name, a.arguments, a.arguments_sha256, a.status, "
    "a.requested_by, a.requested_at, a.expires_at, a.decided_by, a.decided_at, a.note, "
    "a.executed, a.outcome, r.input AS run_input, r.agent_id, g.name AS agent_name, "
    "t.server_alias, t.tool_name AS server_tool "
    "FROM approval_requests a "
    "JOIN agent_runs r ON r.tenant_id = a.tenant_id AND r.id = a.run_id "
    "JOIN agents g ON g.tenant_id = r.tenant_id AND g.id = r.agent_id "
    "JOIN tools t ON t.tenant_id = a.tenant_id AND t.id = a.tool_id "
    "WHERE a.tenant_id = nexus_ctx_tenant() "
)
_INSERT = text(
    "INSERT INTO approval_requests (id, tenant_id, run_id, tool_id, tool_name, arguments, "
    "arguments_sha256, requested_by, expires_at) VALUES (:id, nexus_ctx_tenant(), :run_id, "
    ":tool_id, :tool_name, CAST(:arguments AS jsonb), :sha, :requested_by, "
    "clock_timestamp() + make_interval(secs => :ttl)) RETURNING id"
)
_LIST = text(_SELECT + "AND (CAST(:status AS text) IS NULL OR a.status = :status) "
             "ORDER BY a.requested_at DESC, a.id DESC LIMIT :limit")  # fmt: skip
_GET = text(_SELECT + "AND a.id = :id")
_LOCK = text(
    "SELECT id, run_id, status, expires_at, requested_by, arguments, arguments_sha256, executed, "
    "tool_name, note, clock_timestamp() > expires_at AS expired, outcome, outcome_result "
    "FROM approval_requests "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id FOR UPDATE"
)
_DECIDE = text(
    "UPDATE approval_requests SET status = :status, decided_by = :user, note = :note "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'pending'"
)
_END = text(
    "UPDATE approval_requests SET status = :status, arguments = NULL "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'pending'"
)
_CLEAR = text(
    "UPDATE approval_requests SET arguments = NULL, executed = :executed "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id"
)
_PENDING_FOR_RUN = text(
    "SELECT id FROM approval_requests WHERE tenant_id = nexus_ctx_tenant() AND run_id = :run_id "
    "AND status = 'pending'"
)
_EXPIRED = text(
    "SELECT id, run_id FROM approval_requests WHERE tenant_id = nexus_ctx_tenant() "
    "AND status = 'pending' AND expires_at < clock_timestamp() LIMIT :limit"
)
# A paused run continues with the time it had left when it paused.
_RESUME_RUN = text(
    "UPDATE agent_runs SET status = 'running', heartbeat_at = clock_timestamp(), "
    "deadline_at = clock_timestamp() + make_interval(secs => GREATEST(1, "
    "COALESCE((checkpoint->>'remaining_seconds')::float8, 1))) "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :run_id AND status = 'awaiting_approval'"
)


@dataclass(frozen=True, slots=True)
class ApprovalRow:
    id: uuid.UUID
    run_id: uuid.UUID
    tool_id: uuid.UUID
    tool_name: str
    arguments: dict[str, Any] | None
    arguments_sha256: str
    status: str
    requested_by: uuid.UUID
    requested_at: datetime
    expires_at: datetime
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    note: str | None
    executed: bool
    outcome: str | None  # Milestone 2.2: succeeded | failed | refused | unknown, once known
    run_input: str
    agent_id: uuid.UUID
    agent_name: str
    server_alias: str
    server_tool: str


@dataclass(frozen=True, slots=True)
class LockedApproval:
    id: uuid.UUID
    run_id: uuid.UUID
    status: str
    requested_by: uuid.UUID
    arguments: dict[str, Any] | None
    arguments_sha256: str
    executed: bool
    tool_name: str
    note: str | None
    expired: bool
    outcome: str | None = None  # Milestone 2.2
    outcome_result: str | None = None  # the screened result, until the run finishes


def arguments_hash(arguments: dict[str, Any]) -> str:
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _row(r: Any) -> ApprovalRow:
    return ApprovalRow(
        r.id, r.run_id, r.tool_id, r.tool_name, _json(r.arguments), r.arguments_sha256, r.status,
        r.requested_by, r.requested_at, r.expires_at, r.decided_by, r.decided_at, r.note,
        r.executed, r.outcome, r.run_input, r.agent_id, r.agent_name, r.server_alias,
        r.server_tool,
    )  # fmt: skip


async def create(  # noqa: PLR0917 - the request's fields
    session: AsyncSession,
    run_id: uuid.UUID,
    tool_id: uuid.UUID,
    tool_name: str,
    arguments: dict[str, Any],
    requested_by: uuid.UUID,
    ttl_seconds: int,
) -> uuid.UUID:
    params = {
        "id": uuid.uuid4(), "run_id": run_id, "tool_id": tool_id, "tool_name": tool_name,
        "arguments": json.dumps(arguments), "sha": arguments_hash(arguments),
        "requested_by": requested_by, "ttl": ttl_seconds,
    }  # fmt: skip
    return uuid.UUID(str((await session.execute(_INSERT, params)).scalar_one()))


async def list_requests(
    session: AsyncSession, *, status: str | None, limit: int
) -> list[ApprovalRow]:
    rows = await session.execute(_LIST, {"status": status, "limit": limit})
    return [_row(r) for r in rows.all()]


async def get(session: AsyncSession, approval_id: uuid.UUID) -> ApprovalRow | None:
    row = (await session.execute(_GET, {"id": approval_id})).one_or_none()
    return _row(row) if row is not None else None


async def lock(session: AsyncSession, approval_id: uuid.UUID) -> LockedApproval | None:
    r = (await session.execute(_LOCK, {"id": approval_id})).one_or_none()
    if r is None:
        return None
    return LockedApproval(
        r.id, r.run_id, r.status, r.requested_by, _json(r.arguments), r.arguments_sha256,
        r.executed, r.tool_name, r.note, bool(r.expired), r.outcome, r.outcome_result,
    )  # fmt: skip


async def decide(
    session: AsyncSession, approval_id: uuid.UUID, *, approved: bool, user: uuid.UUID,
    note: str | None,
) -> None:  # fmt: skip
    await session.execute(
        _DECIDE,
        {"id": approval_id, "status": "approved" if approved else "rejected", "user": user,
         "note": note},
    )  # fmt: skip


async def end(session: AsyncSession, approval_id: uuid.UUID, status: str) -> None:
    """pending -> expired | cancelled, clearing the stored arguments."""
    await session.execute(_END, {"id": approval_id, "status": status})


async def clear_arguments(session: AsyncSession, approval_id: uuid.UUID, *, executed: bool) -> None:
    await session.execute(_CLEAR, {"id": approval_id, "executed": executed})


# Overnight audit, checkpoint 3: claim an approved call for execution exactly once. A concurrent
# second UPDATE waits for the first one's row lock, then re-checks ``NOT executed`` (READ
# COMMITTED re-evaluation) and matches nothing, so only one executor can ever claim the call.
# Milestone 2.2: a call to a tool the operator declared idempotent keeps its arguments until its
# outcome is recorded, so an executor that finds it claimed but unresolved can send the same call
# (same idempotency key) again; every other call clears them here, as before.
_MARK_EXECUTED = text(
    "UPDATE approval_requests SET executed = true, "
    "arguments = CASE WHEN CAST(:keep AS boolean) THEN arguments ELSE NULL END "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'approved' AND NOT executed "
    "RETURNING id"
)


async def mark_executed(
    session: AsyncSession, approval_id: uuid.UUID, *, keep_arguments: bool = False
) -> bool:
    """True if this caller claimed the approved call (and must send it); False if it was
    already claimed by another executor (it must not be sent again)."""
    params = {"id": approval_id, "keep": keep_arguments}
    return (await session.execute(_MARK_EXECUTED, params)).first() is not None


# Milestone 2.2: what happened to a claimed call. Recorded once; ``unknown`` may later become
# ``succeeded`` or ``failed`` when the truth arrives (the trigger enforces the same rule).
OUTCOMES = ("succeeded", "failed", "refused", "unknown")
_RECORD_OUTCOME = text(
    "UPDATE approval_requests SET outcome = :outcome, outcome_result = :result, "
    "arguments = NULL "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND executed "
    "AND (outcome IS NULL OR (outcome = 'unknown' AND :outcome IN ('succeeded', 'failed'))) "
    "RETURNING id"
)
_OUTCOME = text(
    "SELECT outcome, outcome_result FROM approval_requests "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id"
)
_CLEAR_RESULTS = text(
    "UPDATE approval_requests SET outcome_result = NULL "
    "WHERE tenant_id = nexus_ctx_tenant() AND run_id = :run_id AND outcome_result IS NOT NULL"
)


async def record_outcome(
    session: AsyncSession, approval_id: uuid.UUID, outcome: str, result: str | None = None
) -> bool:
    """Record the outcome of a claimed call (and, for succeeded/failed, the result the model is
    shown). False if an outcome that may not be replaced was recorded first."""
    if outcome not in OUTCOMES:
        raise ValueError(outcome)
    params = {"id": approval_id, "outcome": outcome,
              "result": result if outcome in ("succeeded", "failed") else None}  # fmt: skip
    return (await session.execute(_RECORD_OUTCOME, params)).first() is not None


async def outcome_of(
    session: AsyncSession, approval_id: uuid.UUID
) -> tuple[str | None, str | None]:
    row = (await session.execute(_OUTCOME, {"id": approval_id})).one_or_none()
    return (row.outcome, row.outcome_result) if row is not None else (None, None)


async def clear_results(session: AsyncSession, run_id: uuid.UUID) -> None:
    """A finished run's tool results leave the approval rows (like its checkpoint)."""
    await session.execute(_CLEAR_RESULTS, {"run_id": run_id})


async def pending_for_run(session: AsyncSession, run_id: uuid.UUID) -> uuid.UUID | None:
    value = (await session.execute(_PENDING_FOR_RUN, {"run_id": run_id})).scalar_one_or_none()
    return uuid.UUID(str(value)) if value is not None else None


async def expired(session: AsyncSession, *, limit: int = 50) -> list[tuple[uuid.UUID, uuid.UUID]]:
    rows = (await session.execute(_EXPIRED, {"limit": limit})).all()
    return [(r.id, r.run_id) for r in rows]


async def resume_run(session: AsyncSession, run_id: uuid.UUID) -> bool:
    result: Any = await session.execute(_RESUME_RUN, {"run_id": run_id})
    return bool(result.rowcount)
