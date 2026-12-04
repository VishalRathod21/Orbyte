"""Legal holds (Milestone 4.1): operator-only, with migration credentials.

A hold suspends every automatic purge in its scope: a whole workspace (``tenant``), one document, or
one person's records in a workspace (``user``: their conversations, the agent runs and evaluations
they started, the documents they uploaded). Holds override every retention setting; workspace
owners can neither see nor lift them, and the runtime role has no privilege on the table at all
(holds can be confidential).

Atomicity: creating a hold takes the workspace's retention lock exclusively (database trigger).
Every purge holds the same lock in shared mode from its hold check until it commits, so a hold is
either committed before a purge looks (the purge refuses) or waits until that purge is done.

Releasing a hold is final and needs a reason; the hold row (who, when, why, released by whom and
why) is the record. A tenant-less audit event names the hold id and scope, never the reason, so the
hold stays invisible to the workspace's own audit log.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import text

from nexus.core.migration_db import AsyncConnection
from nexus.core.orm import new_uuid7

SCOPES: Final = ("tenant", "document", "user")

_INSERT = text(
    "INSERT INTO legal_holds (id, tenant_id, scope, document_id, user_id, reason, created_by) "
    "VALUES (:id, :tenant, :scope, :document, :user, :reason, :operator)"
)
_RELEASE = text(
    "UPDATE legal_holds SET released_at = clock_timestamp(), released_by = :operator, "
    "release_reason = :reason WHERE id = :id AND released_at IS NULL RETURNING tenant_id, scope"
)
_LIST = text(
    "SELECT id, tenant_id, scope, document_id, user_id, reason, created_by, created_at, "
    "released_at, released_by FROM legal_holds "
    "WHERE (CAST(:tenant AS uuid) IS NULL OR tenant_id = CAST(:tenant AS uuid)) "
    "AND (:all OR released_at IS NULL) ORDER BY created_at"
)
_AUDIT = text(
    "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, action, resource_type, "
    "resource_id, outcome, details) VALUES (:id, NULL, 'operator', :actor, :action, "
    "'legal_hold', :hold, 'success', CAST(:details AS jsonb))"
)
# Stable operator actor ids (same namespace as the other operator commands).
_OPERATOR_NAMESPACE: Final = uuid.UUID("6f0c3c4e-2a1b-5d8e-9f47-0b1d2c3e4f50")


class LegalHoldError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LegalHold:
    id: uuid.UUID
    tenant_id: uuid.UUID
    scope: str
    document_id: uuid.UUID | None
    user_id: uuid.UUID | None
    reason: str
    created_by: str
    created_at: datetime
    released_at: datetime | None
    released_by: str | None


def _operator(login: str) -> str:
    cleaned = "".join(c for c in login if c.isalnum() or c in "._@-")[:64]
    return cleaned or "operator"


def _check_reason(reason: str) -> str:
    reason = reason.strip()
    if not 3 <= len(reason) <= 500 or any(ord(c) < 32 for c in reason):
        raise LegalHoldError("the reason must be 3-500 printable characters")
    return reason


async def _audit(
    conn: AsyncConnection, operator: str, action: str, hold: uuid.UUID, **details: str
) -> None:
    await conn.execute(
        _AUDIT,
        {
            "id": new_uuid7(), "actor": uuid.uuid5(_OPERATOR_NAMESPACE, operator),
            "action": action, "hold": str(hold), "details": json.dumps(details),
        },
    )  # fmt: skip


async def place(
    conn: AsyncConnection,
    *,
    tenant_id: uuid.UUID,
    scope: str,
    reason: str,
    operator: str,
    document_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> uuid.UUID:
    if scope not in SCOPES:
        raise LegalHoldError(f"scope must be one of {', '.join(SCOPES)}")
    if (scope == "document") != (document_id is not None) or (scope == "user") != (
        user_id is not None
    ):
        raise LegalHoldError("a document hold names a document; a user hold names a user")
    hold_id = new_uuid7()
    params = {
        "id": hold_id, "tenant": tenant_id, "scope": scope, "document": document_id,
        "user": user_id, "reason": _check_reason(reason), "operator": _operator(operator),
    }  # fmt: skip
    async with conn.begin():
        await conn.execute(_INSERT, params)
        await _audit(conn, operator, "retention.legal_hold_placed", hold_id,
                     tenant_id=str(tenant_id), scope=scope)  # fmt: skip
    return hold_id


async def release(conn: AsyncConnection, hold_id: uuid.UUID, *, reason: str, operator: str) -> bool:
    async with conn.begin():
        row = (
            await conn.execute(
                _RELEASE,
                {"id": hold_id, "operator": _operator(operator), "reason": _check_reason(reason)},
            )
        ).first()
        if row is None:
            return False
        await _audit(conn, operator, "retention.legal_hold_released", hold_id,
                     tenant_id=str(row.tenant_id), scope=row.scope)  # fmt: skip
    return True


async def list_holds(
    conn: AsyncConnection, *, tenant_id: uuid.UUID | None = None, include_released: bool = False
) -> list[LegalHold]:
    rows = await conn.execute(_LIST, {"tenant": tenant_id, "all": include_released})
    return [LegalHold(*row) for row in rows]
