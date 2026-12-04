"""Operator password reset: ``nexus users reset-password`` (decision U1, plan §18.11a, ADR-0017).

Trust boundary: the command runs only where the deployment's database credentials already are,
so whoever can run it could already connect as ``nexus_app``. It adds **no** HTTP surface and no
platform-admin capability, and it uses the same restricted runtime role, runtime guard and RLS
as the API.

Database context: no new elevated context and no new ``SystemPurpose``. The reset runs in the
**target user's own self-scope** in the named tenant (``TenantContext(tenant, user)``). RLS
already gives exactly that scope the two writes this needs:

* ``users`` UPDATE (``id = app.user_id``): the user's own password hash;
* ``auth_sessions`` UPDATE (``user_id = app.user_id``): the user's sessions in every tenant.

The scope grants nothing else. The audit row names the operator (``actor_type = operator``),
not the user.

Safety:
* the password comes from an interactive prompt only (``nexus.cli``), never argv;
* the user must hold an ACTIVE membership in the named tenant, rechecked under a row lock in the
  write transaction;
* the hash update, the revocation of all sessions (their refresh tokens die with them) and the
  audit event share one transaction. If the audit write fails, nothing changes.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from sqlalchemy.exc import IntegrityError

from nexus.core.orm import new_uuid7
from nexus.core.security.passwords import (
    PasswordPolicyError,
    PasswordService,
    validate_password_policy,
)
from nexus.core.tenancy import (
    ActorType,
    InvalidPreauthValueError,
    PreauthLookup,
    SystemPurpose,
    TenantContext,
    TenantDatabase,
)
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.identity import management_repository as mrepo
from nexus.modules.identity import repository as repo
from nexus.modules.identity.service import OWNER_ROLE_ID, RESERVED_SLUGS

RESET_REASON: Final = "password_reset_by_operator"
AUDIT_ACTION: Final = "auth.password_reset_by_operator"
# Stable operator actor ids: uuid5(namespace, OS login), so one operator's actions correlate.
OPERATOR_NAMESPACE: Final = uuid.UUID("6f0c3c4e-2a1b-5d8e-9f47-0b1d2c3e4f50")
# Self-only lookup context: no tenant has the nil id, so only the user's own rows are visible
# (their memberships and those memberships' tenants). Used for one read, never for a write.
_NO_TENANT: Final = uuid.UUID(int=0)
_NOT_FOUND: Final = "No such user with an active membership in that organization"
_NOT_MEMBER: Final = "No such user in that organization"


class OperatorResetError(Exception):
    """The reset was refused. The message is safe to print (no secrets, no hashes)."""


@dataclass(frozen=True, slots=True)
class OperatorResetResult:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_slug: str
    sessions_revoked: int
    operator_id: uuid.UUID


def operator_actor_id(login: str) -> uuid.UUID:
    return uuid.uuid5(OPERATOR_NAMESPACE, login)


async def reset_password_by_operator(
    *,
    db: TenantDatabase,
    audit: AuditService,
    passwords: PasswordService,
    email: str,
    tenant: str,
    new_password: str,
    operator_login: str,
) -> OperatorResetResult:
    try:
        validate_password_policy(new_password)
    except PasswordPolicyError as exc:
        raise OperatorResetError(str(exc)) from None
    try:
        lookup = PreauthLookup.login_email(email)
    except InvalidPreauthValueError:
        raise OperatorResetError(_NOT_FOUND) from None
    async with db.preauth(lookup) as s:
        user = await repo.find_login_user(s, lookup.value)
    if user is None:
        raise OperatorResetError(_NOT_FOUND)

    # Unambiguous tenant: the slug or id of one of the user's ACTIVE memberships.
    wanted = tenant.strip().lower()
    async with db.scoped(TenantContext(tenant_id=_NO_TENANT, user_id=user.id)) as s:
        memberships = await repo.list_active_memberships(s, user.id)
    target = next((m for m in memberships if wanted in {m.slug, str(m.tenant_id)}), None)
    if target is None:
        raise OperatorResetError(_NOT_FOUND)

    new_hash = await asyncio.to_thread(passwords.hash, new_password)
    actor = operator_actor_id(operator_login)
    async with db.scoped(TenantContext(tenant_id=target.tenant_id, user_id=user.id)) as s:
        locked = await repo.lock_membership(s, tenant_id=target.tenant_id, user_id=user.id)
        if locked is None or not locked.membership_active:
            raise OperatorResetError(_NOT_FOUND)  # revoked between lookup and lock
        await repo.set_password_hash(s, user_id=user.id, password_hash=new_hash)
        revoked = await mrepo.revoke_all_user_sessions(s, user_id=user.id, reason=RESET_REASON)
        await audit.record(
            s,
            tenant_id=target.tenant_id,
            meta=RequestMeta(),
            event=AuditEvent(
                AUDIT_ACTION,
                "success",
                "operator",
                actor_id=actor,
                resource_type="user",
                resource_id=str(user.id),
                details={"operator": operator_login[:64], "sessions_revoked": revoked},
            ),
        )
    return OperatorResetResult(user.id, target.tenant_id, target.slug, revoked, actor)


# ============================================================================ bootstrap-tenant

BOOTSTRAP_ACTION: Final = "tenant.bootstrapped"
_SLUG_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$")


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    tenant_id: uuid.UUID
    slug: str
    owner_user_id: uuid.UUID
    created: bool  # False: this owner already owns this slug (safe rerun, nothing changed)
    new_user: bool


async def bootstrap_tenant(
    *,
    db: TenantDatabase,
    audit: AuditService,
    passwords: PasswordService,
    slug: str,
    name: str,
    owner_email: str,
    owner_name: str,
    password_provider: Callable[[], str],
    operator_login: str,
) -> BootstrapResult:
    """Create a tenant and its founding owner in ONE transaction (plan D3, ADR-0018).

    Same database path as signup: the transaction runs in the new owner's self-scope in the new
    tenant, so migration 0009's founding-owner rule applies (an empty tenant, the owner role).
    The founding owner is therefore the only membership the bootstrap can create, and a tenant
    that already has members can never be bootstrapped again.

    * New owner account: ``password_provider`` is called (interactive prompt, never argv).
    * Existing account: attached as founding owner; its password is untouched and never asked.
    * Rerun with the same slug and owner: a no-op (``created=False``). A slug owned by anyone
      else is refused.
    """
    slug = slug.strip().lower()
    if not _SLUG_RE.match(slug) or slug in RESERVED_SLUGS:
        raise OperatorResetError("Invalid or reserved organization slug")
    name = name.strip()
    if not 1 <= len(name) <= 200:
        raise OperatorResetError("Organization name must be 1-200 characters")
    if len(owner_name) > 200:
        raise OperatorResetError("Owner name must be at most 200 characters")
    try:
        lookup = PreauthLookup.login_email(owner_email)
    except InvalidPreauthValueError:
        raise OperatorResetError("Invalid owner email") from None
    email = lookup.value
    async with db.preauth(lookup) as s:
        user = await repo.find_login_user(s, email)

    new_hash: str | None = None
    if user is None:
        user_id = new_uuid7()
        password = password_provider()
        try:
            validate_password_policy(password)
        except PasswordPolicyError as exc:
            raise OperatorResetError(str(exc)) from None
        new_hash = await asyncio.to_thread(passwords.hash, password)
    else:
        if user.status != "active":
            raise OperatorResetError("The owner account is disabled")
        user_id = user.id
        async with db.scoped(TenantContext(tenant_id=_NO_TENANT, user_id=user_id)) as s:
            memberships = await repo.list_active_memberships(s, user_id)
        done = next((m for m in memberships if m.slug == slug and m.role == "owner"), None)
        if done is not None:
            return BootstrapResult(done.tenant_id, slug, user_id, created=False, new_user=False)

    tenant_id = new_uuid7()
    try:
        async with db.scoped(TenantContext(tenant_id=tenant_id, user_id=user_id)) as s:
            await repo.insert_tenant(s, tenant_id=tenant_id, slug=slug, name=name)
            if new_hash is not None:
                await repo.insert_user(
                    s,
                    user_id=user_id,
                    email=email,
                    password_hash=new_hash,
                    full_name=owner_name.strip(),
                )
            await repo.insert_membership(
                s,
                membership_id=new_uuid7(),
                tenant_id=tenant_id,
                user_id=user_id,
                role_id=OWNER_ROLE_ID,
            )
            await audit.record(
                s,
                tenant_id=tenant_id,
                meta=RequestMeta(),
                event=AuditEvent(
                    BOOTSTRAP_ACTION,
                    "success",
                    "operator",
                    actor_id=operator_actor_id(operator_login),
                    resource_type="tenant",
                    resource_id=str(tenant_id),
                    details={
                        "operator": operator_login[:64],
                        "slug": slug,
                        "owner_user_id": str(user_id),
                        "new_user": user is None,
                    },
                ),
            )
    except IntegrityError:
        raise OperatorResetError("Organization slug or owner email already in use") from None
    return BootstrapResult(tenant_id, slug, user_id, created=True, new_user=user is None)


# ============================================================================ sessions revoke-all

REVOKE_ACTION: Final = "auth.sessions_revoked_by_operator"
REVOKE_REASON: Final = "revoked_by_operator"


@dataclass(frozen=True, slots=True)
class RevokeResult:
    tenant_id: uuid.UUID
    user_id: uuid.UUID | None
    sessions_revoked: int


async def revoke_sessions_by_operator(
    *,
    db: TenantDatabase,
    audit: AuditService,
    tenant_id: uuid.UUID,
    email: str | None,
    operator_login: str,
) -> RevokeResult:
    """Revoke active sessions in ONE tenant: everyone's, or one member's (``email``).

    Runs in an operator context: ``TenantContext(tenant, actor_type=OPERATOR,
    purpose=OPERATOR_SESSION_REVOCATION)``. There is no user identity, and RLS
    (``tenant_id = app.tenant_id``) confines both the UPDATE and the audit INSERT to that tenant.
    Revocation is final (0008), so a rerun only revokes what is still active. The revocations and
    the audit row commit together or not at all.
    """
    user_id: uuid.UUID | None = None
    if email is not None:
        try:
            lookup = PreauthLookup.login_email(email)
        except InvalidPreauthValueError:
            raise OperatorResetError(_NOT_MEMBER) from None
        async with db.preauth(lookup) as s:
            user = await repo.find_login_user(s, lookup.value)
        if user is None:
            raise OperatorResetError(_NOT_MEMBER)
        user_id = user.id
    ctx = TenantContext(
        tenant_id=tenant_id,
        actor_type=ActorType.OPERATOR,
        purpose=SystemPurpose.OPERATOR_SESSION_REVOCATION,
    )
    async with db.scoped(ctx) as s:
        if await mrepo.tenant_status(s) is None:
            raise OperatorResetError("No such organization")
        if user_id is not None and not await mrepo.membership_exists(s, user_id):
            raise OperatorResetError(_NOT_MEMBER)
        revoked = await mrepo.revoke_tenant_sessions(s, user_id=user_id, reason=REVOKE_REASON)
        details: dict[str, object] = {
            "operator": operator_login[:64],
            "scope": "user" if user_id else "tenant",
            "sessions_revoked": revoked,
        }
        if user_id is not None:
            details["user_id"] = str(user_id)
        await audit.record(
            s,
            tenant_id=tenant_id,
            meta=RequestMeta(),
            event=AuditEvent(
                REVOKE_ACTION,
                "success",
                "operator",
                actor_id=operator_actor_id(operator_login),
                resource_type="tenant",
                resource_id=str(tenant_id),
                details=details,
            ),
        )
    return RevokeResult(tenant_id, user_id, revoked)
