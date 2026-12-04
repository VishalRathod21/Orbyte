"""Authentication service: signup, login, refresh, logout, tenant switch, /me, password change,
and per-request principal resolution (plan §18.6-18.8, ADR-0011/0012/0013).

Transaction rules:
* Pre-authentication reads use READ ONLY ``preauth`` scopes, one capability each.
* Every state change runs in a ``scoped`` transaction that re-reads and row-locks the
  authoritative rows, and writes its audit event in the same transaction (ADR-0013).
* Rejections are audited in separate transactions (``record_independent`` /
  ``record_unattributed``); an audit failure never turns a rejection into success.
* Argon2 work runs in a worker thread (``asyncio.to_thread``), never on the event loop.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy.exc import DBAPIError, IntegrityError

from nexus.core.config import Settings
from nexus.core.container import Container
from nexus.core.logging import get_logger
from nexus.core.orm import new_uuid7
from nexus.core.security.api_keys import InvalidApiKeyError, digests_match, parse_api_key
from nexus.core.security.authorization import (
    AuthorizationDenied,
    DenialReason,
    MemberRef,
    RoleRef,
    authorize,
    check_member_removal,
    check_role_change,
)
from nexus.core.security.csrf import CsrfError, CsrfTokens, check_request
from nexus.core.security.opaque import (
    InvalidOpaqueTokenError,
    OpaqueToken,
    invitation_token_digest,
    new_refresh_token,
    refresh_token_digest,
)
from nexus.core.security.passwords import (
    PasswordPolicyError,
    PasswordService,
    validate_password_policy,
)
from nexus.core.security.principal import Principal, PrincipalError
from nexus.core.security.rate_limit import (
    AuthRateLimiter,
    RateLimitedError,
    RateLimiterUnavailableError,
    RateLimitPolicy,
)
from nexus.core.security.tokens import (
    AccessTokenClaims,
    AccessTokenCodec,
    TokenVerificationError,
)
from nexus.core.tenancy import (
    ActorType,
    AsyncSession,
    InvalidPreauthValueError,
    PreauthLookup,
    SystemPurpose,
    TenantContext,
    TenantDatabase,
)
from nexus.modules.agents.lifecycle import cancel_member_runs
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.identity import management_repository as mrepo
from nexus.modules.identity import repository as repo
from nexus.modules.identity.errors import (
    ConflictError,
    CsrfRejectedError,
    ForbiddenError,
    InvalidCredentialsError,
    InvalidInvitationError,
    NotFoundError,
    PolicyViolationError,
    RateLimitedResponseError,
    TemporarilyUnavailableError,
    UnauthenticatedError,
)
from nexus.modules.retention.policy import email_pseudonym

log = get_logger(__name__)

OWNER_ROLE_ID: Final = uuid.UUID("00000000-0000-7000-8000-000000000101")
RESERVED_SLUGS: Final = frozenset(
    {
        "admin",
        "api",
        "app",
        "auth",
        "assets",
        "help",
        "login",
        "nexus",
        "root",
        "signup",
        "static",
        "status",
        "support",
        "system",
        "www",
    }
)


# ---------------------------------------------------------------------------- results


@dataclass(frozen=True, slots=True)
class TenantSummary:
    id: uuid.UUID
    slug: str
    name: str
    role: str


@dataclass(frozen=True, slots=True)
class UserSummary:
    id: uuid.UUID
    email: str
    full_name: str


@dataclass(frozen=True, slots=True)
class SessionGrant:
    """A newly issued session: access token + opaque refresh token + CSRF token."""

    access_token: str
    expires_in: int
    refresh_token: OpaqueToken
    refresh_expires_at: datetime
    csrf_token: str
    session_id: uuid.UUID
    user: UserSummary
    tenant: TenantSummary
    tenants: tuple[TenantSummary, ...]


@dataclass(frozen=True, slots=True)
class RefreshGrant:
    access_token: str
    expires_in: int
    refresh_token: OpaqueToken
    refresh_expires_at: datetime
    csrf_token: str


@dataclass(frozen=True, slots=True)
class MeView:
    user: UserSummary
    tenant: TenantSummary
    permissions: tuple[str, ...]
    tenants: tuple[TenantSummary, ...]


@dataclass(frozen=True, slots=True)
class CsrfInputs:
    header_token: str | None
    cookie_token: str | None
    origin: str | None
    sec_fetch_site: str | None


@dataclass(frozen=True, slots=True)
class _Invitee:
    user_id: uuid.UUID
    email: str
    existing: bool
    new_hash: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Joined:
    session_id: uuid.UUID
    refresh: OpaqueToken
    refresh_expires_at: datetime
    user: UserSummary
    tenant: TenantSummary
    tenants: tuple[TenantSummary, ...]


def _summaries(memberships: list[repo.TenantMembership]) -> tuple[TenantSummary, ...]:
    return tuple(
        TenantSummary(m.tenant_id, m.slug, m.name, m.role)
        for m in memberships
        if m.tenant_status == "active"
    )


class IdentityService:
    def __init__(
        self,
        *,
        settings: Settings,
        db: TenantDatabase,
        passwords: PasswordService,
        tokens: AccessTokenCodec,
        csrf: CsrfTokens,
        limiter: AuthRateLimiter,
        audit: AuditService,
    ) -> None:
        self.settings = settings
        self.db = db
        self.passwords = passwords
        self.tokens = tokens
        self.csrf = csrf
        self.limiter = limiter
        self.audit = audit

    # ================================================================== helpers

    async def _limit(
        self, check: object, meta: RequestMeta, action: str, email: str | None
    ) -> None:
        try:
            await check  # type: ignore[misc]
        except RateLimiterUnavailableError as exc:
            await self.audit.record_unattributed(
                AuditEvent(
                    "auth.rate_limiter_unavailable",
                    "denied",
                    "anonymous",
                    details={"operation": action},
                ),
                meta,
            )
            raise TemporarilyUnavailableError(retry_after=exc.retry_after) from None
        except RateLimitedError as exc:
            await self.audit.record_unattributed(
                AuditEvent(
                    "auth.rate_limited",
                    "denied",
                    "anonymous",
                    details={"operation": action, "scope": exc.scope, "email": email},
                ),
                meta,
            )
            raise RateLimitedResponseError(retry_after=exc.retry_after) from None

    async def _limiter_call(self, call: Awaitable[None]) -> None:
        """Bookkeeping calls after password checks: also fail closed."""
        try:
            await call
        except RateLimiterUnavailableError as exc:
            raise TemporarilyUnavailableError(retry_after=exc.retry_after) from None

    def _now(self) -> datetime:
        return datetime.now(UTC)

    async def _open_session(
        self,
        session: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        meta: RequestMeta,
    ) -> tuple[uuid.UUID, OpaqueToken, datetime]:
        """Insert a new auth session + first refresh token inside the caller's transaction."""
        now = self._now()
        session_id = new_uuid7()
        session_expires = now + timedelta(seconds=self.settings.session_max_age_seconds)
        refresh = new_refresh_token()
        refresh_expires = min(
            now + timedelta(seconds=self.settings.refresh_token_ttl_seconds), session_expires
        )
        await repo.insert_session(
            session,
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            expires_at=session_expires,
            ip=meta.ip,
            user_agent=meta.user_agent,
        )
        await repo.insert_refresh_token(
            session,
            token_id=new_uuid7(),
            tenant_id=tenant_id,
            session_id=session_id,
            digest=refresh.digest,
            expires_at=refresh_expires,
        )
        return session_id, refresh, refresh_expires

    def _access_token(
        self, *, user_id: uuid.UUID, tenant_id: uuid.UUID, session_id: uuid.UUID
    ) -> str:
        claims = AccessTokenClaims.new(
            user_id=user_id,
            tenant_id=tenant_id,
            session_id=session_id,
            ttl_seconds=self.settings.access_token_ttl_seconds,
        )
        return self.tokens.encode(claims)

    @staticmethod
    def _user_event(
        action: str, user_id: uuid.UUID, session_id: uuid.UUID | None = None, **details: object
    ) -> AuditEvent:
        return AuditEvent(
            action,
            "success",
            "user",
            actor_id=user_id,
            session_id=session_id,
            resource_type="user",
            resource_id=str(user_id),
            details=details,
        )

    # ================================================================== signup

    async def signup(
        self,
        *,
        email: str,
        password: str,
        full_name: str,
        organization_name: str,
        organization_slug: str,
        meta: RequestMeta,
    ) -> SessionGrant:
        if not self.settings.signup_enabled:
            raise NotFoundError()
        email = email.strip().lower()
        slug = organization_slug.strip().lower()
        if slug in RESERVED_SLUGS:
            raise PolicyViolationError("This organization slug is reserved")
        await self._limit(self.limiter.check_signup(meta.ip or "unknown"), meta, "signup", email)
        try:
            validate_password_policy(password)
        except PasswordPolicyError as exc:
            raise PolicyViolationError(str(exc)) from None
        password_hash = await asyncio.to_thread(self.passwords.hash, password)

        tenant_id, user_id, membership_id = new_uuid7(), new_uuid7(), new_uuid7()
        try:
            async with self.db.scoped(TenantContext(tenant_id=tenant_id, user_id=user_id)) as s:
                await repo.insert_tenant(s, tenant_id=tenant_id, slug=slug, name=organization_name)
                await repo.insert_user(
                    s,
                    user_id=user_id,
                    email=email,
                    password_hash=password_hash,
                    full_name=full_name,
                )
                await repo.insert_membership(
                    s,
                    membership_id=membership_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    role_id=OWNER_ROLE_ID,
                )
                session_id, refresh, refresh_exp = await self._open_session(
                    s, tenant_id=tenant_id, user_id=user_id, meta=meta
                )
                await self.audit.record(
                    s,
                    tenant_id=tenant_id,
                    meta=meta,
                    event=self._user_event("auth.signup", user_id, session_id, tenant_slug=slug),
                )
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", "")
            if constraint in {"uq_users_email", "uq_tenants_slug"} or "unique" in str(exc).lower():
                # U2: duplicate email/slug -> 409 (enumeration risk accepted, rate-limited).
                raise ConflictError("Email or organization slug already in use") from None
            raise
        tenant = TenantSummary(tenant_id, slug, organization_name, "owner")
        return SessionGrant(
            access_token=self._access_token(
                user_id=user_id, tenant_id=tenant_id, session_id=session_id
            ),
            expires_in=self.settings.access_token_ttl_seconds,
            refresh_token=refresh,
            refresh_expires_at=refresh_exp,
            csrf_token=self.csrf.issue(session_id),
            session_id=session_id,
            user=UserSummary(user_id, email, full_name),
            tenant=tenant,
            tenants=(tenant,),
        )

    # ================================================================== login

    async def login(
        self, *, email: str, password: str, tenant_slug: str | None, meta: RequestMeta
    ) -> SessionGrant:
        email = email.strip().lower()
        ip = meta.ip or "unknown"
        await self._limit(self.limiter.check_login(email, ip), meta, "login", email)

        user: repo.LoginUser | None = None
        try:
            lookup = PreauthLookup.login_email(email)
        except InvalidPreauthValueError:
            lookup = None
        if lookup is not None:
            async with self.db.preauth(lookup) as s:
                user = await repo.find_login_user(s, email)

        # Always perform a full Argon2 verification (dummy hash for unknown/disabled/SSO-only).
        stored_hash = user.password_hash if user is not None and user.status == "active" else None
        check = await asyncio.to_thread(
            self.passwords.verify_user_password,
            user.id if user is not None else uuid.uuid4(),
            password,
            stored_hash,
        )
        if check.credential is None:
            await self._limiter_call(self.limiter.record_login_failure(email, ip))
            # Milestone 4.1: never the address, not even its domain. A keyed fingerprint still
            # correlates repeated attempts on one account.
            email_hash = email_pseudonym(email, self.settings.csrf_secret.get_secret_value())
            await self.audit.record_unattributed(
                AuditEvent(
                    "auth.login.failed",
                    "failure",
                    "anonymous",
                    details={"email_hash": email_hash, "reason": "invalid_credentials"},
                ),
                meta,
            )
            raise InvalidCredentialsError()
        await self._limiter_call(self.limiter.record_login_success(email, ip))

        if user is None:  # unreachable: a credential is only issued for a real user
            raise InvalidCredentialsError()
        async with self.db.preauth(PreauthLookup.user_memberships(check.credential)) as s:
            memberships = await repo.list_active_memberships(s, user.id)
        target = self._choose_tenant(memberships, tenant_slug)

        new_hash = None
        if check.needs_rehash:
            new_hash = await asyncio.to_thread(self.passwords.hash, password)

        ctx = TenantContext(tenant_id=target.tenant_id, user_id=user.id)
        async with self.db.scoped(ctx) as s:
            locked = await repo.lock_membership(s, tenant_id=target.tenant_id, user_id=user.id)
            if locked is None or not (locked.membership_active and locked.user_active):
                raise InvalidCredentialsError()  # revoked between lookup and lock
            if not locked.tenant_active:
                raise ForbiddenError("Organization is suspended")
            session_id, refresh, refresh_exp = await self._open_session(
                s, tenant_id=target.tenant_id, user_id=user.id, meta=meta
            )
            await repo.touch_membership(s, locked.membership_id)
            await repo.record_login(s, user_id=user.id, new_password_hash=new_hash)
            profile = await repo.get_user_profile(s, user.id)
            await self.audit.record(
                s,
                tenant_id=target.tenant_id,
                meta=meta,
                event=self._user_event("auth.login.succeeded", user.id, session_id),
            )
        if profile is None:  # unreachable: the user row was just read under lock
            raise UnauthenticatedError()
        return SessionGrant(
            access_token=self._access_token(
                user_id=user.id, tenant_id=target.tenant_id, session_id=session_id
            ),
            expires_in=self.settings.access_token_ttl_seconds,
            refresh_token=refresh,
            refresh_expires_at=refresh_exp,
            csrf_token=self.csrf.issue(session_id),
            session_id=session_id,
            user=UserSummary(profile.id, profile.email, profile.full_name),
            tenant=TenantSummary(target.tenant_id, locked.slug, locked.name, locked.role),
            tenants=_summaries(memberships),
        )

    @staticmethod
    def _choose_tenant(
        memberships: list[repo.TenantMembership], tenant_slug: str | None
    ) -> repo.TenantMembership:
        if tenant_slug:
            for m in memberships:
                if m.slug == tenant_slug.strip().lower():
                    if m.tenant_status != "active":
                        raise ForbiddenError("Organization is suspended")
                    return m
            raise ForbiddenError("No access to this organization")
        for m in memberships:  # ordered by most recently used
            if m.tenant_status == "active":
                return m
        raise ForbiddenError("No active organization for this account")

    # ================================================================== refresh

    async def _locate_refresh(
        self, refresh_value: str | None, csrf: CsrfInputs, meta: RequestMeta, action: str
    ) -> tuple[repo.RefreshTokenRef, bool]:
        """Request-level CSRF, token lookup, then the HMAC session binding. Returns the token
        reference and whether the CSRF token was signed with a previous (rotated) secret."""
        try:
            csrf_value = check_request(
                header_token=csrf.header_token,
                cookie_token=csrf.cookie_token,
                origin=csrf.origin,
                sec_fetch_site=csrf.sec_fetch_site,
                allowed_origins=self.settings.auth_allowed_origins,
            )
        except CsrfError as exc:
            await self.audit.record_unattributed(
                AuditEvent(
                    "auth.csrf_failed",
                    "denied",
                    "anonymous",
                    details={"operation": action, "reason": exc.reason.value},
                ),
                meta,
            )
            raise CsrfRejectedError() from None
        try:
            digest = refresh_token_digest(refresh_value or "")
        except InvalidOpaqueTokenError:
            raise UnauthenticatedError() from None
        async with self.db.preauth(PreauthLookup.refresh_token_hash(digest)) as s:
            ref = await repo.find_refresh_token(s, digest)
        if ref is None:
            await self.audit.record_unattributed(
                AuditEvent(
                    "auth.refresh.failed",
                    "failure",
                    "anonymous",
                    details={"operation": action, "reason": "unknown_token"},
                ),
                meta,
            )
            raise UnauthenticatedError()
        try:
            verification = self.csrf.verify(csrf_value, ref.session_id)
        except CsrfError as exc:
            await self.audit.record_independent(
                TenantContext(
                    tenant_id=ref.tenant_id,
                    actor_type=ActorType.SYSTEM,
                    purpose=SystemPurpose.AUTH_CSRF_FAILURE_AUDIT,
                ),
                AuditEvent(
                    "auth.csrf_failed",
                    "denied",
                    "anonymous",
                    session_id=ref.session_id,
                    details={"operation": action, "reason": exc.reason.value},
                ),
                meta,
            )
            raise CsrfRejectedError() from None
        return ref, verification.rotated

    async def refresh(
        self, *, refresh_value: str | None, csrf: CsrfInputs, meta: RequestMeta
    ) -> RefreshGrant:
        ref, _rotated_secret = await self._locate_refresh(refresh_value, csrf, meta, "refresh")
        # Elevated only after the refresh-token hash AND the session-bound CSRF HMAC verified.
        ctx = TenantContext(
            tenant_id=ref.tenant_id, actor_type=ActorType.SYSTEM, purpose=SystemPurpose.AUTH_REFRESH
        )
        outcome = "invalid"
        try:
            async with self.db.scoped(ctx) as s:
                locked = await repo.lock_refresh_token(s, ref.id)
                if locked is None:
                    outcome = "invalid"
                elif locked.used:
                    # Reuse of a rotated token: revoke the whole session, audit in the SAME
                    # transaction, then commit (we raise only after leaving the block).
                    await repo.revoke_session(s, locked.session_id, "refresh_reuse")
                    await self.audit.record(
                        s,
                        tenant_id=ref.tenant_id,
                        meta=meta,
                        event=AuditEvent(
                            "auth.refresh.reuse_detected",
                            "denied",
                            "user",
                            actor_id=locked.user_id,
                            session_id=locked.session_id,
                            resource_type="session",
                            resource_id=str(locked.session_id),
                        ),
                    )
                    outcome = "reuse"
                elif not (
                    locked.token_live
                    and locked.session_live
                    and not locked.session_revoked
                    and locked.user_active
                    and locked.membership_active
                    and locked.tenant_active
                ):
                    outcome = "invalid"
                else:
                    now = self._now()
                    new_token = new_refresh_token()
                    new_id = new_uuid7()
                    expires = min(
                        now + timedelta(seconds=self.settings.refresh_token_ttl_seconds),
                        locked.session_expires_at,
                    )
                    await repo.insert_refresh_token(
                        s,
                        token_id=new_id,
                        tenant_id=ref.tenant_id,
                        session_id=locked.session_id,
                        digest=new_token.digest,
                        expires_at=expires,
                    )
                    await repo.mark_token_rotated(s, token_id=locked.id, replaced_by=new_id)
                    await repo.touch_session(s, locked.session_id)
                    user_id = locked.user_id
                    outcome = "ok"
        except Exception:
            if outcome == "reuse":
                log.critical("refresh_reuse_revocation_failed", tenant_id=str(ref.tenant_id))
                raise TemporarilyUnavailableError() from None
            raise
        if outcome != "ok":
            raise UnauthenticatedError()
        return RefreshGrant(
            access_token=self._access_token(
                user_id=user_id, tenant_id=ref.tenant_id, session_id=ref.session_id
            ),
            expires_in=self.settings.access_token_ttl_seconds,
            refresh_token=new_token,
            refresh_expires_at=expires,
            # Always re-issued with the CURRENT secret (rotates the token; U4).
            csrf_token=self.csrf.issue(ref.session_id),
        )

    # ================================================================== logout

    async def logout(
        self, *, refresh_value: str | None, csrf: CsrfInputs, meta: RequestMeta
    ) -> None:
        ref, _ = await self._locate_refresh(refresh_value, csrf, meta, "logout")
        ctx = TenantContext(
            tenant_id=ref.tenant_id, actor_type=ActorType.SYSTEM, purpose=SystemPurpose.AUTH_LOGOUT
        )
        async with self.db.scoped(ctx) as s:
            locked = await repo.lock_refresh_token(s, ref.id)
            if locked is not None and await repo.revoke_session(s, locked.session_id, "logout"):
                await self.audit.record(
                    s,
                    tenant_id=ref.tenant_id,
                    meta=meta,
                    event=self._user_event("auth.logout", locked.user_id, locked.session_id),
                )

    # ================================================================== principal

    async def resolve_principal(self, access_token: str) -> Principal:
        """Verify the JWT, then check session/user/membership/tenant in the DB (every request)."""
        try:
            claims = self.tokens.decode(access_token)
        except TokenVerificationError:
            raise UnauthenticatedError() from None
        ctx = TenantContext(tenant_id=claims.tenant_id, user_id=claims.subject)
        async with self.db.scoped(ctx) as s:
            row = await repo.resolve_session_principal(
                s,
                session_id=claims.session_id,
                tenant_id=claims.tenant_id,
                user_id=claims.subject,
            )
        if row is None or row.session_revoked or not row.session_live:
            raise UnauthenticatedError()
        if not (row.user_active and row.membership_active):
            raise UnauthenticatedError()
        if not row.tenant_active:
            raise ForbiddenError("Organization is suspended")
        return Principal.for_user_session(
            tenant_id=claims.tenant_id,
            user_id=claims.subject,
            membership_id=row.membership_id,
            session_id=claims.session_id,
            role=row.role,
            role_rank=row.role_rank,
            role_permissions=row.permissions,
        )

    async def resolve_api_key_principal(self, presented_key: str) -> Principal:
        """API-key principal: prefix lookup (pre-auth), constant-time hash comparison, then the
        same per-request database checks as sessions (key live, tenant active, role perms)."""
        try:
            parsed = parse_api_key(presented_key)
        except InvalidApiKeyError:
            raise UnauthenticatedError() from None
        async with self.db.preauth(PreauthLookup.api_key_prefix(parsed.prefix)) as s:
            ref = await repo.find_api_key(s, parsed.prefix)
        if ref is None or not digests_match(ref.key_hash, parsed.digest):
            raise UnauthenticatedError()
        ctx = TenantContext(tenant_id=ref.tenant_id, actor_type=ActorType.API_KEY)
        async with self.db.scoped(ctx) as s:
            row = await repo.resolve_api_key_principal(s, key_id=ref.id, tenant_id=ref.tenant_id)
            if row is not None and row.key_live and row.tenant_active:
                await repo.touch_api_key(s, ref.id)
        if row is None or not row.key_live:
            raise UnauthenticatedError()
        if not row.tenant_active:
            raise ForbiddenError("Organization is suspended")
        try:
            # Drops forbidden permissions; refuses owner/admin/approver roles outright.
            return Principal.for_api_key(
                tenant_id=ref.tenant_id,
                api_key_id=ref.id,
                role=row.role,
                role_rank=row.role_rank,
                role_permissions=row.permissions,
            )
        except PrincipalError:
            raise UnauthenticatedError() from None

    def authorize(self, principal: Principal, permission: str, *, allow_api_key: bool) -> None:
        """Raise the right HTTP-level error for a denial (the caller audits it)."""
        try:
            authorize(principal, permission, allow_api_key=allow_api_key)
        except AuthorizationDenied:
            raise ForbiddenError() from None

    # ================================================================== membership invariants

    async def _membership_change(  # noqa: PLR0912 - one transaction; each branch is an invariant
        self,
        principal: Principal,
        *,
        membership_id: uuid.UUID,
        meta: RequestMeta,
        new_role_name: str | None,
    ) -> mrepo.MemberRow | None:
        """Shared body for role changes (``new_role_name``) and removals (``None``).

        Returns the member as it is after a role change (None for removals). Removing an
        already-removed member and "changing" a role to the current one are authorized no-ops:
        no write, no audit, no session revocation. Changing the role of a removed member is 409.
        """
        if principal.is_api_key or principal.user_id is None:
            raise ForbiddenError()
        try:
            async with self.db.scoped(principal.tenant_context()) as s:
                target = await repo.lock_membership_by_id(s, membership_id)
                if target is None:
                    raise NotFoundError()  # other tenants' memberships are invisible (RLS)
                owners = await repo.count_active_owners(s)
                ref = MemberRef(
                    user_id=target.user_id,
                    role=RoleRef(target.role, target.role_rank),
                    active=target.active,
                )
                revoked_keys: list[uuid.UUID] = []
                details: dict[str, object]
                if new_role_name is None:
                    check_member_removal(principal, target=ref, active_owner_count=owners)
                    if not target.active:
                        return None  # already removed: idempotent, nothing to revoke or audit
                    # Policy (ADR-0015): the removed member's API keys in this tenant die with the
                    # membership, in this same transaction. (Migration 0007 backstops this.)
                    revoked_keys = await repo.revoke_api_keys_created_by(s, target.user_id)
                    await repo.revoke_membership(s, target.id)
                    # Milestone 4.1: their unfinished agent runs stop with the membership (same
                    # transaction); pending approvals end, so no later decision can resume them.
                    runs = await cancel_member_runs(s, target.user_id)
                    action = "member.removed"
                    details = {
                        "role": target.role,
                        "revoked_key_count": len(revoked_keys),
                        "cancelled_run_count": runs["cancelled"],
                        "cancel_requested_run_count": runs["cancel_requested"],
                    }
                else:
                    role = await repo.find_role(s, new_role_name)
                    if role is None:
                        raise PolicyViolationError("Unknown role")
                    check_role_change(
                        principal,
                        target=ref,
                        new_role=RoleRef(role.name, role.rank),
                        active_owner_count=owners,
                    )
                    if not target.active:
                        raise ConflictError("Membership is not active")
                    if role.name == target.role:
                        return await mrepo.get_member(s, target.id)  # unchanged: no-op
                    await repo.set_membership_role(s, target.id, role.id)
                    action = "member.role_changed"
                    details = {"from": target.role, "to": role.name}
                # Effective immediately: the member's sessions in this tenant end now.
                await repo.revoke_user_sessions_in_tenant(
                    s, user_id=target.user_id, reason=action.replace(".", "_")
                )
                await self.audit.record(
                    s,
                    tenant_id=principal.tenant_id,
                    meta=meta,
                    event=AuditEvent(
                        action,
                        "success",
                        "user",
                        actor_id=principal.user_id,
                        session_id=principal.session_id,
                        resource_type="membership",
                        resource_id=str(target.id),
                        details={**details, "member_user_id": str(target.user_id)},
                    ),
                )
                for key_id in revoked_keys:  # one row per key: tenant + creator attribution kept
                    await self.audit.record(
                        s,
                        tenant_id=principal.tenant_id,
                        meta=meta,
                        event=AuditEvent(
                            "api_key.revoked",
                            "success",
                            "user",
                            actor_id=principal.user_id,
                            session_id=principal.session_id,
                            resource_type="api_key",
                            resource_id=str(key_id),
                            details={
                                "reason": "creator_membership_removed",
                                "created_by": str(target.user_id),
                                "membership_id": str(target.id),
                            },
                        ),
                    )
                return None if new_role_name is None else await mrepo.get_member(s, target.id)
        except AuthorizationDenied as exc:
            await self.record_denial(principal, exc.permission, meta, reason=exc.reason.value)
            if exc.reason is DenialReason.LAST_OWNER:
                raise ConflictError("The organization must keep at least one owner") from None
            raise ForbiddenError() from None
        except DBAPIError as exc:  # database backstop (migration 0006) caught a violation
            state = getattr(exc.orig, "sqlstate", None)
            if state == "23514" and "last owner" in str(exc):
                raise ConflictError("The organization must keep at least one owner") from None
            if state == "42501":
                raise ForbiddenError() from None
            raise

    async def change_member_role(
        self, principal: Principal, *, membership_id: uuid.UUID, role: str, meta: RequestMeta
    ) -> mrepo.MemberRow:
        member = await self._membership_change(
            principal, membership_id=membership_id, meta=meta, new_role_name=role
        )
        if member is None:  # unreachable: the row was just locked in this tenant
            raise NotFoundError()
        return member

    async def remove_member(
        self, principal: Principal, *, membership_id: uuid.UUID, meta: RequestMeta
    ) -> None:
        """Removal by an authorized manager, or self-leave (never the last owner)."""
        await self._membership_change(
            principal, membership_id=membership_id, meta=meta, new_role_name=None
        )

    async def record_denial(
        self,
        principal: Principal,
        permission: str | None,
        meta: RequestMeta,
        *,
        reason: str = DenialReason.MISSING_PERMISSION.value,
    ) -> None:
        """Independent transaction (ADR-0013): the denial stands even if this write fails."""
        await self.audit.record_independent(
            principal.tenant_context(),
            AuditEvent(
                "authz.denied",
                "denied",
                principal.actor_type.value,
                actor_id=principal.actor_id,
                session_id=principal.session_id,
                details={"permission": permission, "reason": reason},
            ),
            meta,
        )

    # ================================================================== tenant switch

    async def switch_tenant(
        self, principal: Principal, *, tenant_id: uuid.UUID, meta: RequestMeta
    ) -> SessionGrant:
        if principal.is_api_key or principal.user_id is None or principal.session_id is None:
            raise ForbiddenError()
        user_id, old_session = principal.user_id, principal.session_id
        ctx = TenantContext(tenant_id=tenant_id, user_id=user_id)
        async with self.db.scoped(ctx) as s:
            locked = await repo.lock_membership(s, tenant_id=tenant_id, user_id=user_id)
            if locked is None or not locked.membership_active:
                raise NotFoundError()  # never reveal whether the organization exists
            if not locked.tenant_active:
                raise ForbiddenError("Organization is suspended")
            session_id, refresh, refresh_exp = await self._open_session(
                s, tenant_id=tenant_id, user_id=user_id, meta=meta
            )
            await repo.touch_membership(s, locked.membership_id)
            # The old session belongs to the same user (RLS: user_id = app.user_id).
            await repo.revoke_session(s, old_session, "tenant_switch")
            profile = await repo.get_user_profile(s, user_id)
            memberships = await repo.list_active_memberships(s, user_id)
            await self.audit.record(
                s,
                tenant_id=tenant_id,
                meta=meta,
                event=self._user_event(
                    "auth.tenant_switched",
                    user_id,
                    session_id,
                    from_tenant=str(principal.tenant_id),
                ),
            )
        # The source tenant records that its session ended (separate tenant, separate tx).
        await self.audit.record_independent(
            TenantContext(tenant_id=principal.tenant_id, user_id=user_id),
            self._user_event(
                "auth.session.revoked",
                user_id,
                old_session,
                reason="tenant_switch",
                to_tenant=str(tenant_id),
            ),
            meta,
        )
        if profile is None:  # unreachable: the user row was just read under lock
            raise UnauthenticatedError()
        return SessionGrant(
            access_token=self._access_token(
                user_id=user_id, tenant_id=tenant_id, session_id=session_id
            ),
            expires_in=self.settings.access_token_ttl_seconds,
            refresh_token=refresh,
            refresh_expires_at=refresh_exp,
            csrf_token=self.csrf.issue(session_id),
            session_id=session_id,
            user=UserSummary(profile.id, profile.email, profile.full_name),
            tenant=TenantSummary(tenant_id, locked.slug, locked.name, locked.role),
            tenants=_summaries(memberships),
        )

    # ================================================================== me / password

    async def me(self, principal: Principal) -> MeView:
        if principal.user_id is None:
            raise ForbiddenError()
        async with self.db.scoped(principal.tenant_context()) as s:
            profile = await repo.get_user_profile(s, principal.user_id)
            memberships = await repo.list_active_memberships(s, principal.user_id)
        if profile is None:
            raise UnauthenticatedError()
        current = next((m for m in memberships if m.tenant_id == principal.tenant_id), None)
        if current is None:  # membership revoked between principal resolution and now
            raise UnauthenticatedError()
        return MeView(
            user=UserSummary(profile.id, profile.email, profile.full_name),
            tenant=TenantSummary(current.tenant_id, current.slug, current.name, principal.role),
            permissions=tuple(sorted(principal.permissions)),
            tenants=_summaries(memberships),
        )

    async def change_password(
        self, principal: Principal, *, current_password: str, new_password: str, meta: RequestMeta
    ) -> None:
        if principal.user_id is None or principal.session_id is None:
            raise ForbiddenError()
        user_id, ip = principal.user_id, meta.ip or "unknown"
        subject = f"user:{user_id}"
        await self._limit(
            self.limiter.check_login(subject, ip, scope="password_change"),
            meta,
            "password_change",
            None,
        )
        try:
            validate_password_policy(new_password)
        except PasswordPolicyError as exc:
            raise PolicyViolationError(str(exc)) from None
        async with self.db.scoped(principal.tenant_context()) as s:
            stored = await repo.get_password_hash(s, user_id)
        check = await asyncio.to_thread(
            self.passwords.verify_user_password, user_id, current_password, stored
        )
        if check.credential is None:
            await self._limiter_call(
                self.limiter.record_login_failure(subject, ip, scope="password_change")
            )
            await self.audit.record_independent(
                principal.tenant_context(),
                AuditEvent(
                    "auth.password_change.failed",
                    "failure",
                    "user",
                    actor_id=user_id,
                    session_id=principal.session_id,
                ),
                meta,
            )
            raise InvalidCredentialsError("Current password is incorrect")
        new_hash = await asyncio.to_thread(self.passwords.hash, new_password)
        async with self.db.scoped(principal.tenant_context()) as s:
            await repo.set_password_hash(s, user_id=user_id, password_hash=new_hash)
            revoked = await repo.revoke_other_user_sessions(
                s, user_id=user_id, keep_session_id=principal.session_id, reason="password_changed"
            )
            await self.audit.record(
                s,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=self._user_event(
                    "auth.password_changed",
                    user_id,
                    principal.session_id,
                    other_sessions_revoked=revoked,
                ),
            )
        await self._limiter_call(
            self.limiter.record_login_success(subject, ip, scope="password_change")
        )

    # ================================================================== invitation acceptance

    async def accept_invitation(
        self, *, token: str, password: str, full_name: str | None, meta: RequestMeta
    ) -> SessionGrant:
        """Public endpoint: the token proves the invitation; the password proves (or creates) the
        account. Plan §18.10, ADR-0017.

        * Any problem with the token (malformed, unknown, expired, revoked, used) gets the same
          400, so the response never says which.
        * An existing account with the invited email must present its current password (401).
        * A new account's password must meet the policy (422); the account is created here.

        User creation, the invitation's acceptance, the membership, the new session and the audit
        event share ONE transaction. Migration 0009 independently refuses the membership unless
        this user accepted a pending, unexpired invitation for this role in this transaction.
        """
        await self._limit(
            self.limiter.check_invitation_accept(meta.ip or "unknown"),
            meta,
            "invitation_accept",
            None,
        )
        invitation = await self._locate_invitation(token, meta)
        invitee = await self._invitee(invitation, password, meta)
        try:
            ctx = TenantContext(tenant_id=invitation.tenant_id, user_id=invitee.user_id)
            async with self.db.scoped(ctx) as s:
                joined = await self._join(
                    s,
                    invitation=invitation,
                    token=token,
                    invitee=invitee,
                    full_name=full_name,
                    meta=meta,
                )
        except IntegrityError:
            # A concurrent signup or acceptance claimed this email first.
            raise ConflictError("Email already in use") from None
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "42501":  # migration 0009 backstop
                raise InvalidInvitationError() from None
            raise
        return SessionGrant(
            access_token=self._access_token(
                user_id=invitee.user_id,
                tenant_id=invitation.tenant_id,
                session_id=joined.session_id,
            ),
            expires_in=self.settings.access_token_ttl_seconds,
            refresh_token=joined.refresh,
            refresh_expires_at=joined.refresh_expires_at,
            csrf_token=self.csrf.issue(joined.session_id),
            session_id=joined.session_id,
            user=joined.user,
            tenant=joined.tenant,
            tenants=joined.tenants,
        )

    async def _locate_invitation(self, token: str, meta: RequestMeta) -> mrepo.InvitationLookup:
        try:
            digest = invitation_token_digest(token)
        except InvalidOpaqueTokenError:
            await self._invitation_failure(meta, "malformed_token")
            raise InvalidInvitationError() from None
        async with self.db.preauth(PreauthLookup.invitation_token_hash(digest)) as s:
            invitation = await mrepo.find_invitation_by_hash(s, digest)
        if invitation is None or not invitation.pending:
            reason = "unknown_token" if invitation is None else "not_pending"
            await self._invitation_failure(meta, reason, invitation)
            raise InvalidInvitationError()
        return invitation

    async def _invitee(
        self, invitation: mrepo.InvitationLookup, password: str, meta: RequestMeta
    ) -> _Invitee:
        """The account the invitation's email belongs to (password verified) or a new one."""
        email = invitation.email.lower()
        async with self.db.preauth(PreauthLookup.login_email(email)) as s:
            user = await repo.find_login_user(s, email)
        if user is None:
            try:
                validate_password_policy(password)
            except PasswordPolicyError as exc:
                raise PolicyViolationError(str(exc)) from None
            new_hash = await asyncio.to_thread(self.passwords.hash, password)
            return _Invitee(new_uuid7(), email, existing=False, new_hash=new_hash)
        stored = user.password_hash if user.status == "active" else None
        check = await asyncio.to_thread(
            self.passwords.verify_user_password, user.id, password, stored
        )
        if check.credential is None:
            await self._invitation_failure(meta, "invalid_credentials", invitation)
            raise InvalidCredentialsError()
        rehash = (
            await asyncio.to_thread(self.passwords.hash, password) if check.needs_rehash else None
        )
        return _Invitee(user.id, email, existing=True, new_hash=rehash)

    async def _join(
        self,
        s: AsyncSession,
        *,
        invitation: mrepo.InvitationLookup,
        token: str,
        invitee: _Invitee,
        full_name: str | None,
        meta: RequestMeta,
    ) -> _Joined:
        """The acceptance transaction. Raising anywhere rolls ALL of it back."""
        tenant_id, user_id = invitation.tenant_id, invitee.user_id
        if not invitee.existing and invitee.new_hash is not None:
            await repo.insert_user(
                s,
                user_id=user_id,
                email=invitee.email,
                password_hash=invitee.new_hash,
                full_name=(full_name or "").strip(),
            )
        locked = await mrepo.lock_invitation(s, invitation.id)
        if locked is None or locked.status != "pending":
            raise InvalidInvitationError()  # used, revoked or expired meanwhile
        if await mrepo.tenant_status(s) != "active":
            raise ForbiddenError("Organization is suspended")
        existing = await repo.lock_membership(s, tenant_id=tenant_id, user_id=user_id)
        if existing is not None and existing.membership_active:
            raise ConflictError("Already a member of this organization")
        # Order matters: migration 0009 looks for this acceptance when the membership row is
        # written; migration 0010 makes the acceptance itself require the raw token.
        await mrepo.accept_invitation(s, invitation_id=invitation.id, user_id=user_id, token=token)
        if existing is None:
            membership_id = new_uuid7()
            await repo.insert_membership(
                s,
                membership_id=membership_id,
                tenant_id=tenant_id,
                user_id=user_id,
                role_id=invitation.role_id,
            )
        else:
            membership_id = existing.membership_id
            await mrepo.reactivate_membership(
                s, membership_id=membership_id, role_id=invitation.role_id
            )
        session_id, refresh, refresh_exp = await self._open_session(
            s, tenant_id=tenant_id, user_id=user_id, meta=meta
        )
        await repo.touch_membership(s, membership_id)
        if invitee.existing:
            await repo.record_login(s, user_id=user_id, new_password_hash=invitee.new_hash)
        profile = await repo.get_user_profile(s, user_id)
        memberships = await repo.list_active_memberships(s, user_id)
        await self.audit.record(
            s,
            tenant_id=tenant_id,
            meta=meta,
            event=AuditEvent(
                "invitation.accepted",
                "success",
                "user",
                actor_id=user_id,
                session_id=session_id,
                resource_type="invitation",
                resource_id=str(invitation.id),
                details={
                    "membership_id": str(membership_id),
                    "role": locked.role,
                    "new_user": not invitee.existing,
                    "rejoined": existing is not None,
                },
            ),
        )
        current = next((m for m in memberships if m.tenant_id == tenant_id), None)
        if profile is None or current is None:  # unreachable: both written above
            raise InvalidInvitationError()
        return _Joined(
            session_id=session_id,
            refresh=refresh,
            refresh_expires_at=refresh_exp,
            user=UserSummary(profile.id, profile.email, profile.full_name),
            tenant=TenantSummary(tenant_id, current.slug, current.name, current.role),
            tenants=_summaries(memberships),
        )

    async def _invitation_failure(
        self, meta: RequestMeta, reason: str, invitation: mrepo.InvitationLookup | None = None
    ) -> None:
        """Rejected acceptance: independent, tenant-less audit row (ADR-0013). The caller is
        unauthenticated, so no tenant context is borrowed on its behalf."""
        details: dict[str, object] = {"reason": reason}
        if invitation is not None:
            details["invitation_id"] = str(invitation.id)
            details["tenant_id"] = str(invitation.tenant_id)
        await self.audit.record_unattributed(
            AuditEvent("invitation.accept_failed", "failure", "anonymous", details=details), meta
        )


def build_identity_service(container: Container) -> IdentityService:
    settings = container.settings
    return IdentityService(
        settings=settings,
        db=container.db,
        passwords=PasswordService(),
        tokens=AccessTokenCodec.from_settings(settings),
        csrf=CsrfTokens.from_settings(settings),
        limiter=AuthRateLimiter(container.redis, RateLimitPolicy.from_settings(settings)),
        audit=AuditService(container.db),
    )
