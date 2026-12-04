"""A workspace's retention settings (Milestone 4.1), on the runtime role.

Anyone in the workspace who may read it sees the effective policy. Only an active **owner** may
change it, and only within the platform limits: checked here (clear errors), and again by the
database (the row's RLS requires an active owner; CHECK constraints are the limits). Legal holds
are not a setting: nothing here can see, bypass or lift one.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantDatabase
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.identity.errors import ForbiddenError, PolicyViolationError
from nexus.modules.retention.policy import (
    API_KEY_DEFAULT_EXPIRY,
    BACKUP_RETENTION_DAYS,
    BOUNDS,
    DEFAULTS,
    DELETED_CONVERSATION_GRACE_DAYS,
    RETENTION_CLASSES,
    RetentionPolicyError,
    effective,
    validate_overrides,
)

_COLUMNS = ", ".join(RETENTION_CLASSES)
_GET = text(
    f"SELECT {_COLUMNS} FROM tenant_retention_settings WHERE tenant_id = nexus_ctx_tenant()"  # noqa: S608 - fixed SQL fragments only, no external input
)
_UPSERT = text(
    f"INSERT INTO tenant_retention_settings (tenant_id, {_COLUMNS}, updated_by) "  # noqa: S608
    f"VALUES (nexus_ctx_tenant(), {', '.join(':' + c for c in RETENTION_CLASSES)}, :user) "
    f"ON CONFLICT (tenant_id) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in RETENTION_CLASSES)
    + ", updated_by = EXCLUDED.updated_by"
)
OWNER_ROLE = "owner"


class RetentionSettingsService:
    def __init__(self, db: TenantDatabase, audit: AuditService) -> None:
        self.db = db
        self.audit = audit

    @staticmethod
    def _describe(overrides: dict[str, int | None], principal: Principal) -> dict[str, Any]:
        return {
            "effective": effective(overrides).as_dict(),
            "overrides": {c: overrides.get(c) for c in RETENTION_CLASSES},
            "defaults": dict(DEFAULTS),
            "bounds": {c: {"min": low, "max": high} for c, (low, high) in BOUNDS.items()},
            "can_edit": principal.role == OWNER_ROLE and not principal.is_api_key,
            "platform": {
                "backup_retention_days": BACKUP_RETENTION_DAYS,
                "deleted_conversation_grace_days": DELETED_CONVERSATION_GRACE_DAYS,
                "api_key_default_expiry_days": API_KEY_DEFAULT_EXPIRY.days,
                "legal_holds_override_retention": True,
            },
        }

    async def get(self, principal: Principal) -> dict[str, Any]:
        async with self.db.scoped(principal.tenant_context()) as session:
            row = (await session.execute(_GET)).mappings().first()
        overrides = {c: (row[c] if row else None) for c in RETENTION_CLASSES}
        return self._describe(overrides, principal)

    async def update(
        self, principal: Principal, values: dict[str, Any], meta: RequestMeta
    ) -> dict[str, Any]:
        if principal.is_api_key or principal.user_id is None or principal.role != OWNER_ROLE:
            raise ForbiddenError("Only workspace owners can change retention settings")
        try:
            checked = validate_overrides(values)
        except RetentionPolicyError as exc:
            raise PolicyViolationError(str(exc)) from None
        async with self.db.scoped(principal.tenant_context()) as session:
            row = (await session.execute(_GET)).mappings().first()
            current = {c: (row[c] if row else None) for c in RETENTION_CLASSES}
            merged = {**current, **checked}
            if merged == current and row is not None:
                return self._describe(current, principal)
            await session.execute(_UPSERT, {**merged, "user": principal.user_id})
            await self.audit.record(
                session,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=AuditEvent(
                    "retention.settings_updated", "success", "user",
                    actor_id=principal.user_id, session_id=principal.session_id,
                    resource_type="tenant", resource_id=str(principal.tenant_id),
                    details={c: {"from": current[c], "to": merged[c]}
                             for c in RETENTION_CLASSES if current[c] != merged[c]},
                ),
            )  # fmt: skip
        return self._describe(merged, principal)
