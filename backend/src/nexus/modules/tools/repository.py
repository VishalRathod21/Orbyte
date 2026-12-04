"""Registered tools (migration 0024). Tenant-confined by RLS; every query also filters on
``nexus_ctx_tenant()`` (ADR-0011)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from nexus.core.tenancy import AsyncSession

_INSERT = text(
    "INSERT INTO tools (id, tenant_id, server_alias, tool_name, description, input_schema, "
    "read_only, requires_approval, created_by) VALUES (:id, nexus_ctx_tenant(), :server, :tool, "
    ":description, CAST(:schema AS jsonb), :read_only, :requires_approval, :created_by) "
    "RETURNING id, server_alias, tool_name, description, input_schema, read_only, "
    "requires_approval, enabled, version, created_by, created_at, updated_at"
)
_LIST = text(
    "SELECT id, server_alias, tool_name, description, input_schema, read_only, "
    "requires_approval, enabled, version, created_by, created_at, updated_at FROM tools "
    "WHERE tenant_id = nexus_ctx_tenant() ORDER BY server_alias, tool_name LIMIT :limit"
)
_GET = text(
    "SELECT id, server_alias, tool_name, description, input_schema, read_only, "
    "requires_approval, enabled, version, created_by, created_at, updated_at FROM tools "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = ANY(CAST(:ids AS uuid[]))"
)
_UPDATE = text(
    "UPDATE tools SET enabled = :enabled, description = :description, "
    "input_schema = CAST(:schema AS jsonb) WHERE tenant_id = nexus_ctx_tenant() AND id = :id "
    "RETURNING id, server_alias, tool_name, description, input_schema, read_only, "
    "requires_approval, enabled, version, created_by, created_at, updated_at"
)


@dataclass(frozen=True, slots=True)
class ToolRow:
    id: uuid.UUID
    server_alias: str
    tool_name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    requires_approval: bool
    enabled: bool
    version: int
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class AlreadyRegistered(Exception):  # noqa: N818 - a refusal, not an error
    pass


def _row(row: Any) -> ToolRow:
    schema = (
        row.input_schema if isinstance(row.input_schema, dict) else json.loads(row.input_schema)
    )
    return ToolRow(
        row.id, row.server_alias, row.tool_name, row.description, schema, row.read_only,
        row.requires_approval, row.enabled, row.version, row.created_by, row.created_at,
        row.updated_at,
    )  # fmt: skip


async def insert(
    session: AsyncSession,
    *,
    server: str,
    tool: str,
    description: str,
    schema: dict[str, Any],
    read_only: bool,
    requires_approval: bool,
    created_by: uuid.UUID,
) -> ToolRow:
    params = {
        "id": uuid.uuid4(), "server": server, "tool": tool, "description": description,
        "schema": json.dumps(schema), "read_only": read_only,
        "requires_approval": requires_approval, "created_by": created_by,
    }  # fmt: skip
    try:
        async with session.begin_nested():
            row = (await session.execute(_INSERT, params)).one()
    except IntegrityError as exc:
        if "uq_tools_tenant_server_tool" in str(exc.orig):
            raise AlreadyRegistered() from None
        raise
    return _row(row)


async def list_tools(session: AsyncSession, *, limit: int = 200) -> list[ToolRow]:
    return [_row(r) for r in (await session.execute(_LIST, {"limit": limit})).all()]


async def get_many(session: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, ToolRow]:
    if not ids:
        return {}
    result = await session.execute(_GET, {"ids": [str(i) for i in ids]})
    return {r.id: _row(r) for r in result.all()}


async def update(
    session: AsyncSession,
    tool_id: uuid.UUID,
    *,
    enabled: bool,
    description: str,
    schema: dict[str, Any],
) -> ToolRow | None:
    params = {
        "id": tool_id, "enabled": enabled, "description": description,
        "schema": json.dumps(schema),
    }  # fmt: skip
    row = (await session.execute(_UPDATE, params)).one_or_none()
    return _row(row) if row is not None else None
