"""Agent storage (migration 0023). Every statement runs in a tenant context; row-level security
confines it to that tenant and each query also filters on ``nexus_ctx_tenant()`` (ADR-0011).

Which runs a member may see (their own, or all for managers) is decided by the service; the
queries take the creator filter as a parameter.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from nexus.core.tenancy import AsyncSession

TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
ACTIVE = ("queued", "running", "awaiting_approval")

_AGENT_COLUMNS = (
    "id, name, description, template, config, enabled, version, created_by, created_at, updated_at"
)
_RUN_COLUMNS = (
    "id, agent_id, agent_version, status, input, output, error_code, step_count, tool_calls, "
    "cancel_requested, idempotency_key, created_by, created_at, started_at, heartbeat_at, "
    "finished_at, deadline_at"
)

_INSERT_AGENT = text(
    "INSERT INTO agents (id, tenant_id, name, description, template, config, created_by) VALUES "  # noqa: S608 - constant column lists only
    "(:id, nexus_ctx_tenant(), :name, :description, :template, CAST(:config AS jsonb), "
    f":created_by) RETURNING {_AGENT_COLUMNS}"
)
_LIST_AGENTS = text(
    f"SELECT {_AGENT_COLUMNS} FROM agents WHERE tenant_id = nexus_ctx_tenant() "  # noqa: S608 - constant column lists only
    "ORDER BY name LIMIT :limit"
)
_GET_AGENT = text(
    f"SELECT {_AGENT_COLUMNS} FROM agents WHERE tenant_id = nexus_ctx_tenant() AND id = :id"  # noqa: S608 - constant column lists only
)
_UPDATE_AGENT = text(
    "UPDATE agents SET name = :name, description = :description, config = CAST(:config AS jsonb), "  # noqa: S608 - constant column lists only
    "enabled = :enabled WHERE tenant_id = nexus_ctx_tenant() AND id = :id "
    f"RETURNING {_AGENT_COLUMNS}"
)
# One workspace's run starts are serialised so the active-run limit cannot be raced past.
_LOCK_STARTS = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('nexus.agent_runs:' || nexus_ctx_tenant(), 0))"
)
_COUNT_ACTIVE = text(
    "SELECT count(*) FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() "
    "AND status IN ('queued', 'running', 'awaiting_approval')"
)
_INSERT_RUN = text(
    "INSERT INTO agent_runs (id, tenant_id, agent_id, agent_version, input, idempotency_key, "  # noqa: S608 - constant column lists only
    "created_by) VALUES (:id, nexus_ctx_tenant(), :agent_id, :agent_version, :input, :key, "
    f":created_by) RETURNING {_RUN_COLUMNS}"
)
_RUN_BY_KEY = text(
    f"SELECT {_RUN_COLUMNS} FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() "  # noqa: S608 - constant column lists only
    "AND agent_id = :agent_id AND idempotency_key = :key"
)
_GET_RUN = text(
    f"SELECT {_RUN_COLUMNS} FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() AND id = :id "  # noqa: S608 - constant column lists only
    "AND (CAST(:creator AS uuid) IS NULL OR created_by = CAST(:creator AS uuid))"
)
_LOCK_RUN = text(
    f"SELECT {_RUN_COLUMNS}, checkpoint FROM agent_runs "  # noqa: S608 - constant column lists only
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id FOR UPDATE"
)
_LIST_RUNS = text(
    f"SELECT {_RUN_COLUMNS} FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() "  # noqa: S608 - constant column lists only
    "AND (CAST(:agent AS uuid) IS NULL OR agent_id = CAST(:agent AS uuid)) "
    "AND (CAST(:creator AS uuid) IS NULL OR created_by = CAST(:creator AS uuid)) "
    "AND (CAST(:after_time AS timestamptz) IS NULL "
    "     OR (created_at, id) < (CAST(:after_time AS timestamptz), CAST(:after_id AS uuid))) "
    "ORDER BY created_at DESC, id DESC LIMIT :limit"
)
_REQUEST_CANCEL = text(
    "UPDATE agent_runs SET cancel_requested = true WHERE tenant_id = nexus_ctx_tenant() "
    "AND id = :id"
)
_SET_STATUS = text(
    "UPDATE agent_runs SET status = :status, error_code = :error_code, "
    "output = CAST(:output AS jsonb), checkpoint = CAST(:checkpoint AS jsonb), "
    "heartbeat_at = clock_timestamp() WHERE tenant_id = nexus_ctx_tenant() AND id = :id"
)
# MW-2 (multi-worker validation): an executor ends ONLY a run that is still running. The
# condition is in the UPDATE itself (atomic under the row lock the UPDATE takes), so an executor
# that was overtaken can never end a run another executor paused (awaiting_approval) or finished.
_FINISH_RUNNING = text(
    "UPDATE agent_runs SET status = :status, error_code = :error_code, "
    "output = CAST(:output AS jsonb), checkpoint = NULL, heartbeat_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'running' "
    "RETURNING step_count"
)
_CLAIM = text(
    "UPDATE agent_runs SET status = 'running', heartbeat_at = clock_timestamp(), "
    "deadline_at = clock_timestamp() + make_interval(secs => :timeout), "
    "checkpoint = CAST(:checkpoint AS jsonb) "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'queued' "
    "RETURNING deadline_at"
)
_CHECKPOINT = text(
    "UPDATE agent_runs SET checkpoint = CAST(:checkpoint AS jsonb), step_count = :steps, "
    "tool_calls = :tool_calls, heartbeat_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'running'"
)
_HEARTBEAT = text(
    "UPDATE agent_runs SET heartbeat_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND status = 'running' "
    "RETURNING cancel_requested"
)
_ADD_EVENT = text(
    "INSERT INTO agent_run_events (id, tenant_id, run_id, type, payload) VALUES "
    "(:id, nexus_ctx_tenant(), :run_id, :type, CAST(:payload AS jsonb)) RETURNING seq"
)
# MW-1 (multi-worker validation): an executor's own events, only while the run is `running`.
# The condition locks the run row (FOR UPDATE, the lock the seq trigger takes anyway), so a
# concurrent transition (another executor finishing or pausing the run) is waited for and then
# re-checked against the committed row (READ COMMITTED): no event can land after `finished`.
_ADD_LIVE_EVENT = text(
    "INSERT INTO agent_run_events (id, tenant_id, run_id, type, payload) "
    "SELECT CAST(:id AS uuid), nexus_ctx_tenant(), CAST(:run_id AS uuid), CAST(:type AS text), "
    "CAST(:payload AS jsonb) WHERE EXISTS (SELECT 1 FROM agent_runs "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = CAST(:run_id AS uuid) AND status = 'running' "
    "FOR UPDATE) RETURNING seq"
)
_EVENTS = text(
    "SELECT seq, type, payload, created_at FROM agent_run_events "
    "WHERE tenant_id = nexus_ctx_tenant() AND run_id = :run_id AND seq > :after "
    "ORDER BY seq LIMIT :limit"
)


@dataclass(frozen=True, slots=True)
class AgentRow:
    id: uuid.UUID
    name: str
    description: str
    template: str
    config: dict[str, Any]
    enabled: bool
    version: int
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RunRow:
    id: uuid.UUID
    agent_id: uuid.UUID
    agent_version: int
    status: str
    input: str
    output: dict[str, Any] | None
    error_code: str | None
    step_count: int
    tool_calls: int
    cancel_requested: bool
    idempotency_key: str | None
    created_by: uuid.UUID
    created_at: datetime
    started_at: datetime | None
    heartbeat_at: datetime | None
    finished_at: datetime | None
    deadline_at: datetime | None

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL


@dataclass(frozen=True, slots=True)
class LockedRun:
    run: RunRow
    checkpoint: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class EventRow:
    seq: int
    type: str
    payload: dict[str, Any]
    created_at: datetime


class NameTaken(Exception):  # noqa: N818 - a refusal, not an error
    pass


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _agent(row: Any) -> AgentRow:
    return AgentRow(
        row.id, row.name, row.description, row.template, _json(row.config), row.enabled,
        row.version, row.created_by, row.created_at, row.updated_at,
    )  # fmt: skip


def _run(row: Any) -> RunRow:
    return RunRow(
        row.id, row.agent_id, row.agent_version, row.status, row.input, _json(row.output),
        row.error_code, row.step_count, row.tool_calls, row.cancel_requested,
        row.idempotency_key, row.created_by, row.created_at, row.started_at, row.heartbeat_at,
        row.finished_at, row.deadline_at,
    )  # fmt: skip


def _dump(value: Any) -> str | None:
    return None if value is None else json.dumps(value, separators=(",", ":"))


# ----------------------------------------------------------------------------- agents


async def create_agent(
    session: AsyncSession,
    *,
    name: str,
    description: str,
    template: str,
    config: dict[str, Any],
    created_by: uuid.UUID,
) -> AgentRow:
    params = {
        "id": uuid.uuid4(), "name": name, "description": description, "template": template,
        "config": _dump(config), "created_by": created_by,
    }  # fmt: skip
    try:
        async with session.begin_nested():
            row = (await session.execute(_INSERT_AGENT, params)).one()
    except IntegrityError as exc:
        if "uq_agents_tenant_name" in str(exc.orig):
            raise NameTaken() from None
        raise
    return _agent(row)


async def list_agents(session: AsyncSession, *, limit: int) -> list[AgentRow]:
    return [_agent(r) for r in (await session.execute(_LIST_AGENTS, {"limit": limit})).all()]


async def get_agent(session: AsyncSession, agent_id: uuid.UUID) -> AgentRow | None:
    row = (await session.execute(_GET_AGENT, {"id": agent_id})).one_or_none()
    return _agent(row) if row is not None else None


async def update_agent(
    session: AsyncSession,
    agent_id: uuid.UUID,
    *,
    name: str,
    description: str,
    config: dict[str, Any],
    enabled: bool,
) -> AgentRow | None:
    params = {
        "id": agent_id, "name": name, "description": description, "config": _dump(config),
        "enabled": enabled,
    }  # fmt: skip
    try:
        async with session.begin_nested():
            row = (await session.execute(_UPDATE_AGENT, params)).one_or_none()
    except IntegrityError as exc:
        if "uq_agents_tenant_name" in str(exc.orig):
            raise NameTaken() from None
        raise
    return _agent(row) if row is not None else None


# ----------------------------------------------------------------------------- runs


async def lock_run_starts(session: AsyncSession) -> int:
    """Serialise run starts in this workspace (transaction lock); returns the active run count."""
    await session.execute(_LOCK_STARTS)
    return int((await session.execute(_COUNT_ACTIVE)).scalar_one())


async def run_by_key(session: AsyncSession, agent_id: uuid.UUID, key: str) -> RunRow | None:
    row = (await session.execute(_RUN_BY_KEY, {"agent_id": agent_id, "key": key})).one_or_none()
    return _run(row) if row is not None else None


async def insert_run(
    session: AsyncSession,
    *,
    agent_id: uuid.UUID,
    agent_version: int,
    input_text: str,
    idempotency_key: str | None,
    created_by: uuid.UUID,
) -> RunRow:
    params = {
        "id": uuid.uuid4(), "agent_id": agent_id, "agent_version": agent_version,
        "input": input_text, "key": idempotency_key, "created_by": created_by,
    }  # fmt: skip
    return _run((await session.execute(_INSERT_RUN, params)).one())


async def get_run(
    session: AsyncSession, run_id: uuid.UUID, *, creator: uuid.UUID | None
) -> RunRow | None:
    """``creator``: only a run this user created (None: any run of the workspace)."""
    row = (await session.execute(_GET_RUN, {"id": run_id, "creator": creator})).one_or_none()
    return _run(row) if row is not None else None


async def lock_run(session: AsyncSession, run_id: uuid.UUID) -> LockedRun | None:
    row = (await session.execute(_LOCK_RUN, {"id": run_id})).one_or_none()
    if row is None:
        return None
    return LockedRun(_run(row), _json(row.checkpoint))


async def list_runs(
    session: AsyncSession,
    *,
    agent_id: uuid.UUID | None,
    creator: uuid.UUID | None,
    limit: int,
    after: tuple[datetime, uuid.UUID] | None,
) -> list[RunRow]:
    params = {
        "agent": agent_id, "creator": creator, "limit": limit,
        "after_time": after[0] if after else None, "after_id": after[1] if after else None,
    }  # fmt: skip
    return [_run(r) for r in (await session.execute(_LIST_RUNS, params)).all()]


async def request_cancel(session: AsyncSession, run_id: uuid.UUID) -> None:
    await session.execute(_REQUEST_CANCEL, {"id": run_id})


async def finish_running(
    session: AsyncSession,
    run_id: uuid.UUID,
    status: str,
    *,
    error_code: str | None = None,
    output: dict[str, Any] | None = None,
) -> int | None:
    """running -> ``status`` (terminal) in one conditional statement; the checkpoint is cleared.
    Returns the run's step count, or None when the run was not running (MW-2): nothing changed."""
    row = (
        await session.execute(
            _FINISH_RUNNING,
            {"id": run_id, "status": status, "error_code": error_code, "output": _dump(output)},
        )
    ).one_or_none()
    return int(row.step_count) if row is not None else None


async def set_status(
    session: AsyncSession,
    run_id: uuid.UUID,
    status: str,
    *,
    error_code: str | None = None,
    output: dict[str, Any] | None = None,
    checkpoint: dict[str, Any] | None = None,
) -> None:
    """Move the run to ``status``; the guard trigger refuses any transition it does not allow."""
    await session.execute(
        _SET_STATUS,
        {
            "id": run_id, "status": status, "error_code": error_code, "output": _dump(output),
            "checkpoint": _dump(checkpoint),
        },
    )  # fmt: skip


async def claim(
    session: AsyncSession, run_id: uuid.UUID, *, timeout_seconds: int, checkpoint: dict[str, Any]
) -> datetime | None:
    """queued -> running with its deadline; None when the run was not queued."""
    row = (
        await session.execute(
            _CLAIM,
            {"id": run_id, "timeout": timeout_seconds, "checkpoint": _dump(checkpoint)},
        )
    ).one_or_none()
    return row.deadline_at if row is not None else None


async def save_checkpoint(
    session: AsyncSession, run_id: uuid.UUID, checkpoint: dict[str, Any], *, steps: int,
    tool_calls: int,
) -> bool:  # fmt: skip
    result: Any = await session.execute(
        _CHECKPOINT,
        {"id": run_id, "checkpoint": _dump(checkpoint), "steps": steps, "tool_calls": tool_calls},
    )
    return bool(result.rowcount)


async def heartbeat(session: AsyncSession, run_id: uuid.UUID) -> bool | None:
    """Record liveness; returns whether a cancel was requested (None: the run is not running)."""
    row = (await session.execute(_HEARTBEAT, {"id": run_id})).one_or_none()
    return bool(row.cancel_requested) if row is not None else None


async def add_event(
    session: AsyncSession, run_id: uuid.UUID, event_type: str, payload: dict[str, Any]
) -> int:
    """Append an event unconditionally. For writers that already hold or set the run's state in
    the same transaction (``started``, ``approval_*``, ``finished``)."""
    params = {"id": uuid.uuid4(), "run_id": run_id, "type": event_type, "payload": _dump(payload)}
    return int((await session.execute(_ADD_EVENT, params)).scalar_one())


async def add_live_event(
    session: AsyncSession, run_id: uuid.UUID, event_type: str, payload: dict[str, Any]
) -> int | None:
    """Append an event of the executor working on the run, only while the run is ``running``.
    Returns its seq, or None when the run finished or was paused by another executor (MW-1)."""
    params = {"id": uuid.uuid4(), "run_id": run_id, "type": event_type, "payload": _dump(payload)}
    seq = (await session.execute(_ADD_LIVE_EVENT, params)).scalar_one_or_none()
    return int(seq) if seq is not None else None


async def events(
    session: AsyncSession, run_id: uuid.UUID, *, after: int, limit: int
) -> list[EventRow]:
    rows = await session.execute(_EVENTS, {"run_id": run_id, "after": after, "limit": limit})
    return [EventRow(r.seq, r.type, _json(r.payload), r.created_at) for r in rows.all()]
