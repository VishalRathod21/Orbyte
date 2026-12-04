"""Tenant-scoped audit-log reads (plan §18.10 ``GET /audit-log``, U5, U6).

* Always under the caller's tenant context. RLS (``tenant_id = nexus_ctx_tenant()``) plus the
  explicit filter mean another tenant's rows, and tenant-less (pre-auth) rows, are never visible.
  Platform-level reads are deferred (U5).
* Newest first, keyset pagination on ``(created_at, id)``; every filter is a bound parameter.
* ``details`` were redacted and size-bounded when written (``AuditService``), and are returned
  as stored.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text

from nexus.core.pagination import InvalidCursorError, decode_time_id_cursor, encode_cursor
from nexus.core.security.authorization import authorize
from nexus.core.security.principal import Principal
from nexus.core.tenancy import AsyncSession, TenantDatabase


@dataclass(frozen=True, slots=True)
class AuditFilters:
    action: str | None = None
    actor_id: uuid.UUID | None = None
    outcome: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    since: datetime | None = None  # inclusive
    until: datetime | None = None  # exclusive


@dataclass(frozen=True, slots=True)
class AuditEntry:
    id: uuid.UUID
    created_at: datetime
    actor_type: str
    actor_id: uuid.UUID | None
    session_id: uuid.UUID | None
    action: str
    resource_type: str | None
    resource_id: str | None
    outcome: str
    request_id: str | None
    ip: str | None
    user_agent: str | None
    details: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AuditPage:
    items: list[AuditEntry]
    next_cursor: str | None


_QUERY = text(
    "SELECT id, created_at, actor_type, actor_id, session_id, action, resource_type, "
    "resource_id, outcome, request_id, host(ip) AS ip, user_agent, details "
    "FROM audit_log WHERE tenant_id = nexus_ctx_tenant() "
    "AND (CAST(:action AS text) IS NULL OR action = CAST(:action AS text)) "
    "AND (CAST(:actor_id AS uuid) IS NULL OR actor_id = CAST(:actor_id AS uuid)) "
    "AND (CAST(:outcome AS text) IS NULL OR outcome = CAST(:outcome AS text)) "
    "AND (CAST(:resource_type AS text) IS NULL OR resource_type = CAST(:resource_type AS text)) "
    "AND (CAST(:resource_id AS text) IS NULL OR resource_id = CAST(:resource_id AS text)) "
    "AND (CAST(:since AS timestamptz) IS NULL OR created_at >= CAST(:since AS timestamptz)) "
    "AND (CAST(:until AS timestamptz) IS NULL OR created_at < CAST(:until AS timestamptz)) "
    "AND (CAST(:c_at AS timestamptz) IS NULL "
    "     OR (created_at, id) < (CAST(:c_at AS timestamptz), CAST(:c_id AS uuid))) "
    "ORDER BY created_at DESC, id DESC LIMIT :limit"
)


async def _fetch(
    session: AsyncSession,
    filters: AuditFilters,
    before: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> list[AuditEntry]:
    rows = (
        await session.execute(
            _QUERY,
            {
                "action": filters.action,
                "actor_id": filters.actor_id,
                "outcome": filters.outcome,
                "resource_type": filters.resource_type,
                "resource_id": filters.resource_id,
                "since": filters.since,
                "until": filters.until,
                "c_at": before[0] if before else None,
                "c_id": before[1] if before else None,
                "limit": limit,
            },
        )
    ).mappings()
    entries = []
    for row in rows:
        data = dict(row)
        details = data["details"]
        data["details"] = json.loads(details) if isinstance(details, str) else dict(details)
        entries.append(AuditEntry(**data))
    return entries


class InvalidAuditQueryError(ValueError):
    """Malformed cursor or filter combination (HTTP 422)."""


class AuditQueryService:
    def __init__(self, db: TenantDatabase) -> None:
        self._db = db

    async def query(
        self, principal: Principal, filters: AuditFilters, *, cursor: str | None, limit: int
    ) -> AuditPage:
        # Same policy function as the route's require("audit:read"); API keys never pass (U6).
        authorize(principal, "audit:read", allow_api_key=False)
        for bound in (filters.since, filters.until):
            if bound is not None and bound.tzinfo is None:
                raise InvalidAuditQueryError("from/to must include a timezone")
        if filters.since and filters.until and filters.since >= filters.until:
            raise InvalidAuditQueryError("'from' must be earlier than 'to'")
        before = None
        if cursor is not None:
            try:
                before = decode_time_id_cursor(cursor)
            except InvalidCursorError:
                raise InvalidAuditQueryError("Invalid cursor") from None
        async with self._db.scoped(principal.tenant_context()) as s:
            rows = await _fetch(s, filters, before, limit + 1)
        if len(rows) <= limit:
            return AuditPage(rows, None)
        last = rows[limit - 1]
        return AuditPage(rows[:limit], encode_cursor(last.created_at.isoformat(), str(last.id)))
