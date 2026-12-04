"""Audit event recording with the ADR-0013 transaction semantics.

* :meth:`AuditService.record` writes in the **caller's transaction**. Use it for state-changing
  security actions. Failures propagate, so the action rolls back with its audit record.
* :meth:`AuditService.record_independent` writes a tenant-scoped event in its **own transaction**.
  Use it for rejections and detections. Failures are logged at ERROR (metadata only) and swallowed:
  the rejection stands.
* :meth:`AuditService.record_unattributed` writes a ``tenant_id IS NULL`` event through the
  approved audit-only scope (no context; guard allows only audit inserts), with the same failure
  handling as ``record_independent``.

Details are redacted (``core.security.redaction``) and size-bounded before insert, so benign but
large details can never make a security action fail on the 8 KB constraint.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import text

from nexus.core.audit_capability import issue_audit_capability
from nexus.core.logging import get_logger
from nexus.core.orm import new_uuid7
from nexus.core.security.redaction import redact
from nexus.core.tenancy import AsyncSession, TenantContext, TenantDatabase

log = get_logger(__name__)

MAX_DETAILS_BYTES: Final = 8000  # below the 8192-byte DB constraint, leaving headroom
_REQUEST_ID_RE: Final = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

_INSERT = text(
    "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, session_id, action, "
    "resource_type, resource_id, outcome, request_id, ip, user_agent, details) VALUES "
    "(:id, :tenant_id, :actor_type, :actor_id, :session_id, :action, :resource_type, "
    ":resource_id, :outcome, :request_id, CAST(:ip AS inet), :user_agent, "
    "CAST(:details AS jsonb))"
)


@dataclass(frozen=True, slots=True)
class RequestMeta:
    ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class AuditEvent:
    action: str
    outcome: str  # success | failure | denied
    actor_type: str  # user | api_key | task | operator | system | anonymous
    actor_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


def _details_json(details: Mapping[str, Any]) -> str:
    encoded = json.dumps(redact(dict(details)), default=str, separators=(",", ":"))
    if len(encoded.encode()) > MAX_DETAILS_BYTES:
        encoded = json.dumps({"_truncated": True, "keys": sorted(map(str, details))[:50]})
    return encoded


def _params(tenant_id: uuid.UUID | None, event: AuditEvent, meta: RequestMeta) -> dict[str, Any]:
    request_id = (
        meta.request_id if meta.request_id and _REQUEST_ID_RE.match(meta.request_id) else None
    )
    return {
        "id": new_uuid7(),
        "tenant_id": tenant_id,
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
        "session_id": event.session_id,
        "action": event.action,
        "resource_type": event.resource_type,
        "resource_id": event.resource_id,
        "outcome": event.outcome,
        "request_id": request_id,
        "ip": meta.ip,
        "user_agent": (meta.user_agent or "")[:512] or None,
        "details": _details_json(event.details),
    }


class AuditService:
    def __init__(self, db: TenantDatabase) -> None:
        self._db = db

    async def record(
        self, session: AsyncSession, *, tenant_id: uuid.UUID, event: AuditEvent, meta: RequestMeta
    ) -> None:
        """Same-transaction write. Raises on failure (caller's transaction rolls back)."""
        await session.execute(_INSERT, _params(tenant_id, event, meta))

    async def record_independent(
        self, ctx: TenantContext, event: AuditEvent, meta: RequestMeta
    ) -> bool:
        """Own tenant-scoped transaction for rejections. Never raises; returns success."""
        try:
            async with self._db.scoped(ctx) as session:
                await session.execute(_INSERT, _params(ctx.tenant_id, event, meta))
        except Exception as exc:  # the rejection must stand even if auditing fails
            self._log_failure(event, ctx.tenant_id, exc)
            return False
        return True

    async def record_unattributed(self, event: AuditEvent, meta: RequestMeta) -> bool:
        """Tenant-less event via the audit-only scope. Never raises; returns success."""
        try:
            async with self._db.audit_only(issue_audit_capability()) as session:
                await session.execute(_INSERT, _params(None, event, meta))
        except Exception as exc:
            self._log_failure(event, None, exc)
            return False
        return True

    @staticmethod
    def _log_failure(event: AuditEvent, tenant_id: uuid.UUID | None, exc: Exception) -> None:
        # Secondary record (ADR-0013): metadata only, never details or credentials.
        log.error(
            "audit_write_failed",
            action=event.action,
            outcome=event.outcome,
            actor_type=event.actor_type,
            tenant_id=str(tenant_id) if tenant_id else None,
            error=type(exc).__name__,
        )
