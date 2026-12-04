"""Tenant, member, role, invitation and API-key management (M1 step 7, plan §18.10, ADR-0017).

Authorization:
* Routers declare the permission with ``deps.require(...)``. Services re-check it with the same
  pure policy (``core.security.authorization``), so a service called from anywhere else is still
  safe. There is no second policy implementation.
* Authority comes from the principal, which is rebuilt from the database on every request
  (decision D4). Role and rank ceilings use the ``check_*`` policy functions, and migrations
  0006/0007/0009 enforce the same invariants again in PostgreSQL.
* API-key principals only reach the read endpoints that opt in (``tenant:read``,
  ``members:read``, ``roles:read``). Every write is session-only.

Transactions (ADR-0013):
* Each mutation and its success audit event share one ``scoped`` transaction under the caller's
  own context. If the audit write fails, the mutation rolls back.
* Denials are audited by ``IdentityService.record_denial`` in an independent transaction.

Tenant isolation: every query runs under the caller's tenant context and filters on
``nexus_ctx_tenant()``. Another tenant's id is simply not found (404), exactly like an id that
doesn't exist.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy.exc import DBAPIError, IntegrityError

from nexus.core.orm import new_uuid7
from nexus.core.pagination import (
    InvalidCursorError,
    decode_id_cursor,
    encode_cursor,
)
from nexus.core.security.api_keys import generate_api_key
from nexus.core.security.authorization import (
    AuthorizationDenied,
    DenialReason,
    RoleRef,
    authorize,
    check_api_key_role,
    check_assignable_role,
)
from nexus.core.security.opaque import new_invitation_token
from nexus.core.security.principal import Principal
from nexus.core.security.redaction import is_sensitive_key
from nexus.modules.audit.service import AuditEvent, RequestMeta
from nexus.modules.identity import management_repository as mrepo
from nexus.modules.identity import repository as repo
from nexus.modules.identity.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PolicyViolationError,
)
from nexus.modules.identity.service import IdentityService
from nexus.modules.retention.policy import API_KEY_DEFAULT_EXPIRY

MAX_SETTINGS_BYTES: Final = 8192  # DB allows 16 KB; keep headroom
MAX_SETTINGS_DEPTH: Final = 5
API_KEY_MIN_LIFETIME: Final = timedelta(minutes=5)
API_KEY_MAX_LIFETIME: Final = timedelta(days=730)
_PREFIX_RETRIES: Final = 3


@dataclass(frozen=True, slots=True)
class Page[T]:
    items: list[T]
    next_cursor: str | None


def _page[T](rows: list[T], limit: int, key: Callable[[T], uuid.UUID]) -> Page[T]:
    """``rows`` was fetched with ``limit + 1``: the extra row only signals another page."""
    if len(rows) <= limit:
        return Page(rows, None)
    items = rows[:limit]
    return Page(items, encode_cursor(str(key(items[-1]))))


def _cursor(cursor: str | None) -> uuid.UUID | None:
    if cursor is None:
        return None
    try:
        return decode_id_cursor(cursor)
    except InvalidCursorError:
        raise PolicyViolationError("Invalid cursor") from None


def _same_json(a: object, b: object) -> bool:
    """Equality as JSON values (G2.12 fix): Python's ``1 == True`` must not hide a settings change.

    Opt-ins such as ``external_inference_enabled`` accept only the exact JSON value ``true``; with
    plain ``==`` an update from ``1`` to ``true`` looked unchanged and was silently not saved.
    """
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _check_settings(value: Any, depth: int = 0) -> None:
    """Tenant settings are configuration, never a credential store (secrets need a vault)."""
    if depth > MAX_SETTINGS_DEPTH:
        raise PolicyViolationError("Settings are nested too deeply")
    if isinstance(value, dict):
        for key, item in value.items():
            if is_sensitive_key(key):
                raise PolicyViolationError("Settings cannot contain credentials or secrets")
            _check_settings(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_settings(item, depth + 1)


class ManagementService:
    def __init__(self, identity: IdentityService) -> None:
        self.identity = identity
        self.db = identity.db
        self.audit = identity.audit
        self.settings = identity.settings

    # ================================================================== helpers

    async def _authorize(
        self, principal: Principal, permission: str, meta: RequestMeta, *, allow_api_key: bool
    ) -> None:
        """Service-level re-check with the same policy function the route dependency uses."""
        try:
            authorize(principal, permission, allow_api_key=allow_api_key)
        except AuthorizationDenied as exc:
            await self.identity.record_denial(principal, permission, meta, reason=exc.reason.value)
            raise ForbiddenError() from None

    async def _denied(
        self, principal: Principal, exc: AuthorizationDenied, meta: RequestMeta
    ) -> None:
        await self.identity.record_denial(principal, exc.permission, meta, reason=exc.reason.value)

    @staticmethod
    def _event(
        principal: Principal,
        action: str,
        resource_type: str,
        resource_id: uuid.UUID,
        **details: object,
    ) -> AuditEvent:
        return AuditEvent(
            action,
            "success",
            principal.actor_type.value,
            actor_id=principal.actor_id,
            session_id=principal.session_id,
            resource_type=resource_type,
            resource_id=str(resource_id),
            details=details,
        )

    @staticmethod
    def _backstop(exc: DBAPIError) -> None:
        """Map a database-invariant violation (migrations 0006-0009) to a clean HTTP error."""
        if getattr(exc.orig, "sqlstate", None) == "42501":
            raise ForbiddenError() from None

    # ================================================================== tenant

    async def get_tenant(self, principal: Principal, meta: RequestMeta) -> mrepo.TenantRow:
        await self._authorize(principal, "tenant:read", meta, allow_api_key=True)
        async with self.db.scoped(principal.tenant_context()) as s:
            tenant = await mrepo.get_tenant(s)
        if tenant is None:  # unreachable: the principal was resolved against this tenant
            raise NotFoundError()
        return tenant

    async def update_tenant(
        self,
        principal: Principal,
        *,
        name: str | None,
        settings: dict[str, Any] | None,
        meta: RequestMeta,
    ) -> mrepo.TenantRow:
        """``name`` replaces the display name; ``settings`` replaces the whole settings object."""
        await self._authorize(principal, "tenant:update", meta, allow_api_key=False)
        if name is not None:
            name = name.strip()
            if not 1 <= len(name) <= 200:
                raise PolicyViolationError("Name must be 1-200 characters")
        if settings is not None:
            _check_settings(settings)
            if len(json.dumps(settings, separators=(",", ":")).encode()) > MAX_SETTINGS_BYTES:
                raise PolicyViolationError("Settings are too large")
        async with self.db.scoped(principal.tenant_context()) as s:
            current = await mrepo.lock_tenant(s)
            if current is None:
                raise NotFoundError()
            new_name = current.name if name is None else name
            new_settings = current.settings if settings is None else settings
            changed: list[str] = []
            if new_name != current.name:
                changed.append("name")
            if not _same_json(new_settings, current.settings):
                changed.append("settings")
            if not changed:
                return current
            updated = await mrepo.update_tenant(s, name=new_name, settings=new_settings)
            if updated is None:  # unreachable: locked above
                raise NotFoundError()
            details: dict[str, object] = {"changed": changed}
            if "name" in changed:
                details["name"] = {"from": current.name, "to": new_name}
            if "settings" in changed:
                # Key names only: values stay out of the audit trail.
                details["settings_keys"] = sorted(
                    k
                    for k in set(current.settings) | set(new_settings)
                    if not _same_json(current.settings.get(k), new_settings.get(k))
                )[:50]
            await self.audit.record(
                s,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=self._event(
                    principal, "tenant.updated", "tenant", principal.tenant_id, **details
                ),
            )
        return updated

    # ================================================================== members & roles

    async def list_members(
        self,
        principal: Principal,
        *,
        status: str | None,
        cursor: str | None,
        limit: int,
        meta: RequestMeta,
    ) -> Page[mrepo.MemberRow]:
        await self._authorize(principal, "members:read", meta, allow_api_key=True)
        after = _cursor(cursor)
        async with self.db.scoped(principal.tenant_context()) as s:
            rows = await mrepo.list_members(s, status=status, after=after, limit=limit + 1)
        return _page(rows, limit, lambda r: r.membership_id)

    async def change_member_role(
        self, principal: Principal, *, membership_id: uuid.UUID, role: str, meta: RequestMeta
    ) -> mrepo.MemberRow:
        await self._authorize(principal, "members:manage", meta, allow_api_key=False)
        return await self.identity.change_member_role(
            principal, membership_id=membership_id, role=role, meta=meta
        )

    async def remove_member(
        self, principal: Principal, *, membership_id: uuid.UUID, meta: RequestMeta
    ) -> None:
        """Self-leave needs no permission; removing others needs ``members:manage`` (the policy
        function decides, after the target is loaded)."""
        if principal.is_api_key:
            await self._authorize(principal, "members:manage", meta, allow_api_key=False)
        await self.identity.remove_member(principal, membership_id=membership_id, meta=meta)

    async def list_roles(self, principal: Principal, meta: RequestMeta) -> list[mrepo.RoleListing]:
        await self._authorize(principal, "roles:read", meta, allow_api_key=True)
        async with self.db.scoped(principal.tenant_context()) as s:
            return await mrepo.list_roles(s)

    # ================================================================== invitations

    async def create_invitation(
        self, principal: Principal, *, email: str, role: str, meta: RequestMeta
    ) -> tuple[mrepo.InvitationRow, str]:
        """Returns the invitation and its one-time token (only its hash is stored)."""
        await self._authorize(principal, "members:manage", meta, allow_api_key=False)
        if principal.user_id is None:  # unreachable: session-only
            raise ForbiddenError()
        email = email.strip().lower()
        token = new_invitation_token()
        invitation_id = new_uuid7()
        expires_at = datetime.now(UTC) + timedelta(seconds=self.settings.invitation_ttl_seconds)
        try:
            async with self.db.scoped(principal.tenant_context()) as s:
                target_role = await repo.find_role(s, role)
                if target_role is None:
                    raise PolicyViolationError("Unknown role")
                check_assignable_role(principal, RoleRef(target_role.name, target_role.rank))
                if await mrepo.active_member_with_email(s, email):
                    raise ConflictError("This person is already a member")
                for old in await mrepo.pending_invitations_for(s, email):
                    if old.status == "pending":
                        raise ConflictError("A pending invitation already exists for this email")
                    # Expired but never resolved: supersede it (it also frees the unique index).
                    await mrepo.revoke_invitation(s, old.id)
                    await self.audit.record(
                        s,
                        tenant_id=principal.tenant_id,
                        meta=meta,
                        event=self._event(
                            principal, "invitation.revoked", "invitation", old.id,
                            reason="expired_superseded", email=old.email, role=old.role,
                        ),
                    )  # fmt: skip
                await mrepo.insert_invitation(
                    s,
                    invitation_id=invitation_id,
                    email=email,
                    role_id=target_role.id,
                    digest=token.digest,
                    invited_by=principal.user_id,
                    expires_at=expires_at,
                )
                await self.audit.record(
                    s,
                    tenant_id=principal.tenant_id,
                    meta=meta,
                    event=self._event(
                        principal, "invitation.created", "invitation", invitation_id,
                        email=email, role=target_role.name, expires_at=expires_at.isoformat(),
                    ),
                )  # fmt: skip
                created = await mrepo.get_invitation(s, invitation_id)
        except AuthorizationDenied as exc:
            await self._denied(principal, exc, meta)
            raise ForbiddenError() from None
        except IntegrityError:
            # Concurrent invitation for the same email (uq_invitations_pending_email).
            raise ConflictError("A pending invitation already exists for this email") from None
        except DBAPIError as exc:
            self._backstop(exc)
            raise
        if created is None:  # unreachable: inserted above
            raise NotFoundError()
        return created, token.value

    async def list_invitations(
        self,
        principal: Principal,
        *,
        status: str | None,
        cursor: str | None,
        limit: int,
        meta: RequestMeta,
    ) -> Page[mrepo.InvitationRow]:
        await self._authorize(principal, "members:manage", meta, allow_api_key=False)
        after = _cursor(cursor)
        async with self.db.scoped(principal.tenant_context()) as s:
            rows = await mrepo.list_invitations(s, status=status, after=after, limit=limit + 1)
        return _page(rows, limit, lambda r: r.id)

    async def revoke_invitation(
        self, principal: Principal, *, invitation_id: uuid.UUID, meta: RequestMeta
    ) -> None:
        """404 if not in this tenant; 409 if already accepted; a no-op if already revoked."""
        await self._authorize(principal, "members:manage", meta, allow_api_key=False)
        try:
            async with self.db.scoped(principal.tenant_context()) as s:
                invitation = await mrepo.lock_invitation(s, invitation_id)
                if invitation is None:
                    raise NotFoundError()
                check_assignable_role(principal, RoleRef(invitation.role, invitation.role_rank))
                if invitation.status == "accepted":
                    raise ConflictError("Invitation was already accepted")
                if invitation.status == "revoked":
                    return
                await mrepo.revoke_invitation(s, invitation_id)
                await self.audit.record(
                    s,
                    tenant_id=principal.tenant_id,
                    meta=meta,
                    event=self._event(
                        principal, "invitation.revoked", "invitation", invitation_id,
                        reason="revoked_by_user", email=invitation.email, role=invitation.role,
                    ),
                )  # fmt: skip
        except AuthorizationDenied as exc:
            await self._denied(principal, exc, meta)
            raise ForbiddenError() from None
        except DBAPIError as exc:
            self._backstop(exc)
            raise

    # ================================================================== API keys

    @staticmethod
    def _check_expiry(expires_at: datetime | None) -> None:
        if expires_at is None:
            return
        if expires_at.tzinfo is None:
            raise PolicyViolationError("expires_at must include a timezone")
        now = datetime.now(UTC)
        if expires_at < now + API_KEY_MIN_LIFETIME:
            raise PolicyViolationError("expires_at must be at least 5 minutes in the future")
        if expires_at > now + API_KEY_MAX_LIFETIME:
            raise PolicyViolationError("expires_at must be within 730 days")

    async def create_api_key(
        self,
        principal: Principal,
        *,
        name: str,
        role: str,
        expires_at: datetime | None,
        meta: RequestMeta,
    ) -> tuple[mrepo.ApiKeyRow, str]:
        """Returns the key metadata and the full secret, which is never retrievable again."""
        await self._authorize(principal, "apikeys:manage", meta, allow_api_key=False)
        if principal.user_id is None:  # unreachable: session-only
            raise ForbiddenError()
        name = name.strip()
        if not 1 <= len(name) <= 100:
            raise PolicyViolationError("Name must be 1-100 characters")
        self._check_expiry(expires_at)
        if expires_at is None:
            # Milestone 4.1 (approved policy): a key without an explicit expiry expires in 90 days.
            expires_at = datetime.now(UTC) + API_KEY_DEFAULT_EXPIRY
        for attempt in range(_PREFIX_RETRIES):
            generated = generate_api_key()
            key_id = new_uuid7()
            try:
                async with self.db.scoped(principal.tenant_context()) as s:
                    key_role = await repo.find_role(s, role)
                    if key_role is None:
                        raise PolicyViolationError("Unknown role")
                    check_api_key_role(principal, RoleRef(key_role.name, key_role.rank))
                    await mrepo.insert_api_key(
                        s,
                        key_id=key_id,
                        name=name,
                        prefix=generated.prefix,
                        digest=generated.digest,
                        role_id=key_role.id,
                        created_by=principal.user_id,
                        expires_at=expires_at,
                    )
                    await self.audit.record(
                        s,
                        tenant_id=principal.tenant_id,
                        meta=meta,
                        event=self._event(
                            principal, "api_key.created", "api_key", key_id,
                            name=name, role=key_role.name, prefix=generated.prefix,
                            expires_at=expires_at.isoformat() if expires_at else None,
                        ),
                    )  # fmt: skip
                    created = await mrepo.get_api_key(s, key_id)
            except AuthorizationDenied as exc:
                await self._denied(principal, exc, meta)
                if exc.reason is DenialReason.ROLE_NOT_ALLOWED_FOR_API_KEY:
                    raise PolicyViolationError(
                        "API keys may only use the developer, member or viewer roles"
                    ) from None
                raise ForbiddenError() from None
            except IntegrityError as exc:
                if "uq_api_keys_prefix" in str(exc) and attempt + 1 < _PREFIX_RETRIES:
                    continue  # 62^12 prefixes: practically unreachable, but never a 500
                raise
            except DBAPIError as exc:
                self._backstop(exc)
                raise
            if created is None:  # unreachable: inserted above
                raise NotFoundError()
            return created, generated.full_key
        raise RuntimeError("unreachable: prefix retries exhausted")  # pragma: no cover

    async def list_api_keys(
        self,
        principal: Principal,
        *,
        status: str | None,
        cursor: str | None,
        limit: int,
        meta: RequestMeta,
    ) -> Page[mrepo.ApiKeyRow]:
        await self._authorize(principal, "apikeys:manage", meta, allow_api_key=False)
        after = _cursor(cursor)
        async with self.db.scoped(principal.tenant_context()) as s:
            rows = await mrepo.list_api_keys(s, status=status, after=after, limit=limit + 1)
        return _page(rows, limit, lambda r: r.id)

    async def revoke_api_key(
        self, principal: Principal, *, key_id: uuid.UUID, meta: RequestMeta
    ) -> None:
        """404 if not in this tenant; a no-op if already revoked. Revocation is final
        (migration 0007): the key fails authentication on its very next request."""
        await self._authorize(principal, "apikeys:manage", meta, allow_api_key=False)
        try:
            async with self.db.scoped(principal.tenant_context()) as s:
                key = await mrepo.lock_api_key(s, key_id)
                if key is None:
                    raise NotFoundError()
                check_api_key_role(principal, RoleRef(key.role, key.role_rank))
                if key.revoked_at is not None:
                    return
                await mrepo.revoke_api_key(s, key_id)
                await self.audit.record(
                    s,
                    tenant_id=principal.tenant_id,
                    meta=meta,
                    event=self._event(
                        principal, "api_key.revoked", "api_key", key_id,
                        reason="revoked_by_user", created_by=str(key.created_by),
                        prefix=key.prefix,
                    ),
                )  # fmt: skip
        except AuthorizationDenied as exc:
            await self._denied(principal, exc, meta)
            raise ForbiddenError() from None
        except DBAPIError as exc:
            self._backstop(exc)
            raise
