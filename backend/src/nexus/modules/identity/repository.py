"""Identity data access: parameterized SQL only, always inside a scoped/pre-auth session.

The session (and therefore the RLS context) is chosen by the service; every query here relies on
RLS and also filters explicitly (defence in depth, ADR-0011).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession

# ---------------------------------------------------------------------------- rows


@dataclass(frozen=True, slots=True)
class LoginUser:
    id: uuid.UUID
    password_hash: str | None
    status: str


@dataclass(frozen=True, slots=True)
class TenantMembership:
    membership_id: uuid.UUID
    tenant_id: uuid.UUID
    slug: str
    name: str
    tenant_status: str
    role: str


@dataclass(frozen=True, slots=True)
class RefreshTokenRef:
    id: uuid.UUID
    tenant_id: uuid.UUID
    session_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class LockedRefreshToken:
    id: uuid.UUID
    used: bool
    token_live: bool
    session_id: uuid.UUID
    user_id: uuid.UUID
    session_revoked: bool
    session_live: bool
    session_expires_at: datetime
    user_active: bool
    membership_active: bool
    tenant_active: bool


@dataclass(frozen=True, slots=True)
class SessionPrincipalRow:
    session_revoked: bool
    session_live: bool
    user_active: bool
    membership_id: uuid.UUID
    membership_active: bool
    tenant_active: bool
    role: str
    role_rank: int
    permissions: frozenset[str]


@dataclass(frozen=True, slots=True)
class LockedMembership:
    membership_id: uuid.UUID
    membership_active: bool
    tenant_active: bool
    user_active: bool
    slug: str
    name: str
    role: str


@dataclass(frozen=True, slots=True)
class UserProfile:
    id: uuid.UUID
    email: str
    full_name: str


async def _one(session: AsyncSession, sql: str, **params: Any) -> Any:
    return (await session.execute(text(sql), params)).mappings().first()


# ---------------------------------------------------------------------------- pre-auth reads


async def find_login_user(session: AsyncSession, email: str) -> LoginUser | None:
    row = await _one(
        session, "SELECT id, password_hash, status FROM users WHERE email = :email", email=email
    )
    return LoginUser(row["id"], row["password_hash"], row["status"]) if row else None


async def list_active_memberships(
    session: AsyncSession, user_id: uuid.UUID
) -> list[TenantMembership]:
    rows = (
        await session.execute(
            text(
                "SELECT m.id, m.tenant_id, t.slug, t.name, t.status, r.name AS role "
                "FROM memberships m JOIN tenants t ON t.id = m.tenant_id "
                "JOIN roles r ON r.id = m.role_id "
                "WHERE m.user_id = :uid AND m.status = 'active' "
                "ORDER BY m.last_accessed_at DESC NULLS LAST, m.created_at"
            ),
            {"uid": user_id},
        )
    ).mappings()
    return [
        TenantMembership(r["id"], r["tenant_id"], str(r["slug"]), r["name"], r["status"], r["role"])
        for r in rows
    ]


async def find_refresh_token(session: AsyncSession, digest: bytes) -> RefreshTokenRef | None:
    row = await _one(
        session,
        "SELECT id, tenant_id, session_id FROM refresh_tokens WHERE token_hash = :h",
        h=digest,
    )
    return RefreshTokenRef(row["id"], row["tenant_id"], row["session_id"]) if row else None


# ---------------------------------------------------------------------------- authenticated reads


async def lock_refresh_token(
    session: AsyncSession, token_id: uuid.UUID
) -> LockedRefreshToken | None:
    """Row-lock the token AND its session (concurrent refresh/logout serialize here)."""
    row = await _one(
        session,
        "SELECT rt.id, rt.used_at IS NOT NULL AS used, rt.expires_at > now() AS token_live, "
        "s.id AS session_id, s.user_id, s.revoked_at IS NOT NULL AS session_revoked, "
        "s.expires_at > now() AS session_live, s.expires_at AS session_expires_at, "
        "u.status = 'active' AS user_active, m.status = 'active' AS membership_active, "
        "t.status = 'active' AS tenant_active "
        "FROM refresh_tokens rt "
        "JOIN auth_sessions s ON s.tenant_id = rt.tenant_id AND s.id = rt.session_id "
        "JOIN users u ON u.id = s.user_id "
        "JOIN memberships m ON m.tenant_id = s.tenant_id AND m.user_id = s.user_id "
        "JOIN tenants t ON t.id = s.tenant_id "
        "WHERE rt.id = :id FOR UPDATE OF rt, s",
        id=token_id,
    )
    if row is None:
        return None
    return LockedRefreshToken(**dict(row))


async def resolve_session_principal(
    session: AsyncSession, *, session_id: uuid.UUID, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> SessionPrincipalRow | None:
    """Per-request authorization check (decision D4): one indexed query."""
    row = await _one(
        session,
        "SELECT s.revoked_at IS NOT NULL AS session_revoked, s.expires_at > now() AS session_live, "
        "u.status = 'active' AS user_active, m.id AS membership_id, "
        "m.status = 'active' AS membership_active, t.status = 'active' AS tenant_active, "
        "r.name AS role, r.rank AS role_rank, "
        "coalesce(array_agg(rp.permission) FILTER (WHERE rp.permission IS NOT NULL), '{}') "
        "AS permissions "
        "FROM auth_sessions s JOIN users u ON u.id = s.user_id "
        "JOIN memberships m ON m.tenant_id = s.tenant_id AND m.user_id = s.user_id "
        "JOIN tenants t ON t.id = s.tenant_id JOIN roles r ON r.id = m.role_id "
        "LEFT JOIN role_permissions rp ON rp.role_id = r.id "
        "WHERE s.id = :sid AND s.tenant_id = :tid AND s.user_id = :uid "
        "GROUP BY s.id, u.id, m.id, t.id, r.id",
        sid=session_id,
        tid=tenant_id,
        uid=user_id,
    )
    if row is None:
        return None
    data = dict(row)
    data["permissions"] = frozenset(data["permissions"])
    return SessionPrincipalRow(**data)


async def lock_membership(
    session: AsyncSession, *, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> LockedMembership | None:
    row = await _one(
        session,
        "SELECT m.id AS membership_id, m.status = 'active' AS membership_active, "
        "t.status = 'active' AS tenant_active, u.status = 'active' AS user_active, "
        "t.slug, t.name, r.name AS role "
        "FROM memberships m JOIN tenants t ON t.id = m.tenant_id "
        "JOIN users u ON u.id = m.user_id JOIN roles r ON r.id = m.role_id "
        "WHERE m.tenant_id = :tid AND m.user_id = :uid FOR UPDATE OF m",
        tid=tenant_id,
        uid=user_id,
    )
    if row is None:
        return None
    data = dict(row)
    data["slug"] = str(data["slug"])
    return LockedMembership(**data)


async def get_user_profile(session: AsyncSession, user_id: uuid.UUID) -> UserProfile | None:
    row = await _one(session, "SELECT id, email, full_name FROM users WHERE id = :id", id=user_id)
    return UserProfile(row["id"], str(row["email"]), row["full_name"]) if row else None


async def get_password_hash(session: AsyncSession, user_id: uuid.UUID) -> str | None:
    row = await _one(session, "SELECT password_hash FROM users WHERE id = :id", id=user_id)
    return row["password_hash"] if row else None


# ---------------------------------------------------------------------------- writes


async def insert_tenant(
    session: AsyncSession, *, tenant_id: uuid.UUID, slug: str, name: str
) -> None:
    await session.execute(
        text("INSERT INTO tenants (id, slug, name) VALUES (:id, :slug, :name)"),
        {"id": tenant_id, "slug": slug, "name": name},
    )


async def insert_user(
    session: AsyncSession, *, user_id: uuid.UUID, email: str, password_hash: str, full_name: str
) -> None:
    await session.execute(
        text(
            "INSERT INTO users (id, email, password_hash, full_name) "
            "VALUES (:id, :email, :hash, :name)"
        ),
        {"id": user_id, "email": email, "hash": password_hash, "name": full_name},
    )


async def insert_membership(
    session: AsyncSession,
    *,
    membership_id: uuid.UUID,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    role_id: uuid.UUID,
) -> None:
    await session.execute(
        text(
            "INSERT INTO memberships (id, tenant_id, user_id, role_id) "
            "VALUES (:id, :tid, :uid, :rid)"
        ),
        {"id": membership_id, "tid": tenant_id, "uid": user_id, "rid": role_id},
    )


async def insert_session(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    expires_at: datetime,
    ip: str | None,
    user_agent: str | None,
) -> None:
    await session.execute(
        text(
            "INSERT INTO auth_sessions (id, tenant_id, user_id, expires_at, ip, user_agent) "
            "VALUES (:id, :tid, :uid, :exp, CAST(:ip AS inet), :ua)"
        ),
        {
            "id": session_id,
            "tid": tenant_id,
            "uid": user_id,
            "exp": expires_at,
            "ip": ip,
            "ua": (user_agent or "")[:512] or None,
        },
    )


async def insert_refresh_token(
    session: AsyncSession,
    *,
    token_id: uuid.UUID,
    tenant_id: uuid.UUID,
    session_id: uuid.UUID,
    digest: bytes,
    expires_at: datetime,
) -> None:
    await session.execute(
        text(
            "INSERT INTO refresh_tokens (id, tenant_id, session_id, token_hash, expires_at) "
            "VALUES (:id, :tid, :sid, :h, :exp)"
        ),
        {"id": token_id, "tid": tenant_id, "sid": session_id, "h": digest, "exp": expires_at},
    )


async def mark_token_rotated(
    session: AsyncSession, *, token_id: uuid.UUID, replaced_by: uuid.UUID
) -> None:
    await session.execute(
        text("UPDATE refresh_tokens SET used_at = now(), replaced_by = :new WHERE id = :id"),
        {"id": token_id, "new": replaced_by},
    )


async def touch_session(session: AsyncSession, session_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE auth_sessions SET last_used_at = now() WHERE id = :id"), {"id": session_id}
    )


async def revoke_session(session: AsyncSession, session_id: uuid.UUID, reason: str) -> bool:
    result = await session.execute(
        text(
            "UPDATE auth_sessions SET revoked_at = now(), revoked_reason = :reason "
            "WHERE id = :id AND revoked_at IS NULL"
        ),
        {"id": session_id, "reason": reason},
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def revoke_other_user_sessions(
    session: AsyncSession, *, user_id: uuid.UUID, keep_session_id: uuid.UUID, reason: str
) -> int:
    """All of the user's other sessions, in every tenant (RLS: user_id = app.user_id)."""
    result = await session.execute(
        text(
            "UPDATE auth_sessions SET revoked_at = now(), revoked_reason = :reason "
            "WHERE user_id = :uid AND id <> :keep AND revoked_at IS NULL"
        ),
        {"uid": user_id, "keep": keep_session_id, "reason": reason},
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


async def touch_membership(session: AsyncSession, membership_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE memberships SET last_accessed_at = now() WHERE id = :id"),
        {"id": membership_id},
    )


async def record_login(
    session: AsyncSession, *, user_id: uuid.UUID, new_password_hash: str | None
) -> None:
    if new_password_hash:
        await session.execute(
            text("UPDATE users SET last_login_at = now(), password_hash = :h WHERE id = :id"),
            {"id": user_id, "h": new_password_hash},
        )
    else:
        await session.execute(
            text("UPDATE users SET last_login_at = now() WHERE id = :id"), {"id": user_id}
        )


async def set_password_hash(
    session: AsyncSession, *, user_id: uuid.UUID, password_hash: str
) -> None:
    await session.execute(
        text("UPDATE users SET password_hash = :h WHERE id = :id"),
        {"id": user_id, "h": password_hash},
    )


# ---------------------------------------------------------------------------- API keys (step 6)


@dataclass(frozen=True, slots=True)
class ApiKeyRef:
    id: uuid.UUID
    tenant_id: uuid.UUID
    key_hash: bytes


@dataclass(frozen=True, slots=True)
class ApiKeyPrincipalRow:
    key_live: bool
    tenant_active: bool
    role: str
    role_rank: int
    permissions: frozenset[str]


async def find_api_key(session: AsyncSession, prefix: str) -> ApiKeyRef | None:
    row = await _one(
        session, "SELECT id, tenant_id, key_hash FROM api_keys WHERE prefix = :p", p=prefix
    )
    return ApiKeyRef(row["id"], row["tenant_id"], bytes(row["key_hash"])) if row else None


async def resolve_api_key_principal(
    session: AsyncSession, *, key_id: uuid.UUID, tenant_id: uuid.UUID
) -> ApiKeyPrincipalRow | None:
    """Per-request check for API keys: not revoked or expired, tenant active, role permissions."""
    row = await _one(
        session,
        "SELECT (k.revoked_at IS NULL AND (k.expires_at IS NULL OR k.expires_at > now())) "
        "AS key_live, t.status = 'active' AS tenant_active, r.name AS role, r.rank AS role_rank, "
        "coalesce(array_agg(rp.permission) FILTER (WHERE rp.permission IS NOT NULL), '{}') "
        "AS permissions "
        "FROM api_keys k JOIN tenants t ON t.id = k.tenant_id JOIN roles r ON r.id = k.role_id "
        "LEFT JOIN role_permissions rp ON rp.role_id = r.id "
        "WHERE k.id = :id AND k.tenant_id = :tid GROUP BY k.id, t.id, r.id",
        id=key_id,
        tid=tenant_id,
    )
    if row is None:
        return None
    data = dict(row)
    data["permissions"] = frozenset(data["permissions"])
    return ApiKeyPrincipalRow(**data)


async def touch_api_key(session: AsyncSession, key_id: uuid.UUID) -> None:
    """Throttled: at most one write per key per minute."""
    await session.execute(
        text(
            "UPDATE api_keys SET last_used_at = now() WHERE id = :id "
            "AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')"
        ),
        {"id": key_id},
    )


# ---------------------------------------------------------------------------- membership admin


@dataclass(frozen=True, slots=True)
class MembershipRow:
    id: uuid.UUID
    user_id: uuid.UUID
    role: str
    role_rank: int
    active: bool


@dataclass(frozen=True, slots=True)
class RoleRow:
    id: uuid.UUID
    name: str
    rank: int


async def lock_membership_by_id(
    session: AsyncSession, membership_id: uuid.UUID
) -> MembershipRow | None:
    """RLS confines this to the current tenant: another tenant's id simply isn't found."""
    row = await _one(
        session,
        "SELECT m.id, m.user_id, r.name AS role, r.rank AS role_rank, "
        "m.status = 'active' AS active FROM memberships m JOIN roles r ON r.id = m.role_id "
        "WHERE m.id = :id AND m.tenant_id = nexus_ctx_tenant() FOR UPDATE OF m",
        id=membership_id,
    )
    return MembershipRow(**dict(row)) if row else None


async def find_role(session: AsyncSession, name: str) -> RoleRow | None:
    """System role or a role of the current tenant (RLS)."""
    row = await _one(
        session,
        "SELECT id, name, rank FROM roles WHERE name = :n "
        "AND (tenant_id IS NULL OR tenant_id = nexus_ctx_tenant()) "
        "ORDER BY tenant_id NULLS FIRST LIMIT 1",
        n=name,
    )
    return RoleRow(row["id"], row["name"], row["rank"]) if row else None


async def count_active_owners(session: AsyncSession) -> int:
    row = await _one(
        session,
        "SELECT count(*) AS n FROM memberships m JOIN roles r ON r.id = m.role_id "
        "WHERE m.tenant_id = nexus_ctx_tenant() AND m.status = 'active' AND r.name = 'owner' "
        "AND r.tenant_id IS NULL",
    )
    return int(row["n"]) if row else 0


async def set_membership_role(
    session: AsyncSession, membership_id: uuid.UUID, role_id: uuid.UUID
) -> None:
    await session.execute(
        text("UPDATE memberships SET role_id = :r WHERE id = :id"),
        {"id": membership_id, "r": role_id},
    )


async def revoke_membership(session: AsyncSession, membership_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE memberships SET status = 'revoked' WHERE id = :id"), {"id": membership_id}
    )


async def revoke_api_keys_created_by(session: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    """Revoke every active API key ``user_id`` created in the context tenant (ADR-0015).

    Uses the existing creator relationship (``api_keys.created_by``). Other members' keys are
    untouched. Returns the revoked key ids, sorted, for the audit trail.
    """
    result = await session.execute(
        text(
            "UPDATE api_keys SET revoked_at = now() "
            "WHERE tenant_id = nexus_ctx_tenant() AND created_by = :uid AND revoked_at IS NULL "
            "RETURNING id"
        ),
        {"uid": user_id},
    )
    return sorted(row[0] for row in result)


async def revoke_user_sessions_in_tenant(
    session: AsyncSession, *, user_id: uuid.UUID, reason: str
) -> int:
    result = await session.execute(
        text(
            "UPDATE auth_sessions SET revoked_at = now(), revoked_reason = :reason "
            "WHERE tenant_id = nexus_ctx_tenant() AND user_id = :uid AND revoked_at IS NULL"
        ),
        {"uid": user_id, "reason": reason},
    )
    return int(result.rowcount)  # type: ignore[attr-defined]
