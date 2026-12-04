"""Data access for tenant, member, role, invitation and API-key management (M1 step 7).

Same rules as ``repository``: parameterized SQL only, always inside a session the service opened
with the caller's context, and every tenant query filters ``tenant_id = nexus_ctx_tenant()``
explicitly on top of RLS (ADR-0011). Other tenants' rows are therefore never found, so they look
exactly like missing rows.

Hashes (``token_hash``, ``key_hash``) are written here but never selected back out.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession

# ---------------------------------------------------------------------------- rows


@dataclass(frozen=True, slots=True)
class TenantRow:
    id: uuid.UUID
    slug: str
    name: str
    plan: str
    status: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MemberRow:
    membership_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    full_name: str
    role: str
    status: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RoleListing:
    id: uuid.UUID
    name: str
    description: str
    rank: int
    permissions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class InvitationRow:
    id: uuid.UUID
    email: str
    role: str
    role_rank: int
    status: str  # pending | expired | accepted | revoked
    invited_by: uuid.UUID
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None
    revoked_at: datetime | None


@dataclass(frozen=True, slots=True)
class InvitationLookup:
    """Pre-auth view of an invitation found by token hash (no hash returned)."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    email: str
    role_id: uuid.UUID
    pending: bool  # not accepted, not revoked, not expired


@dataclass(frozen=True, slots=True)
class ApiKeyRow:
    id: uuid.UUID
    name: str
    prefix: str
    role: str
    role_rank: int
    status: str  # active | expired | revoked
    created_by: uuid.UUID
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


async def _one(session: AsyncSession, sql: str, **params: Any) -> Any:
    return (await session.execute(text(sql), params)).mappings().first()


async def _all(session: AsyncSession, sql: str, **params: Any) -> list[Any]:
    return list((await session.execute(text(sql), params)).mappings().all())


# ---------------------------------------------------------------------------- tenant

_TENANT_COLUMNS = "id, slug, name, plan, status, settings, created_at, updated_at"


def _tenant(row: Any) -> TenantRow:
    data = dict(row)
    data["slug"] = str(data["slug"])
    data["settings"] = dict(data["settings"] or {})
    return TenantRow(**data)


async def get_tenant(session: AsyncSession) -> TenantRow | None:
    row = await _one(
        session,
        f"SELECT {_TENANT_COLUMNS} FROM tenants WHERE id = nexus_ctx_tenant()",  # noqa: S608 - constant column list
    )
    return _tenant(row) if row else None


async def lock_tenant(session: AsyncSession) -> TenantRow | None:
    row = await _one(
        session,
        f"SELECT {_TENANT_COLUMNS} FROM tenants WHERE id = nexus_ctx_tenant() FOR UPDATE",  # noqa: S608 - constant column list
    )
    return _tenant(row) if row else None


async def update_tenant(
    session: AsyncSession, *, name: str, settings: dict[str, Any]
) -> TenantRow | None:
    row = await _one(
        session,
        "UPDATE tenants SET name = :name, settings = CAST(:settings AS jsonb) "  # noqa: S608 - constant column list
        f"WHERE id = nexus_ctx_tenant() RETURNING {_TENANT_COLUMNS}",
        name=name,
        settings=json.dumps(settings, separators=(",", ":")),
    )
    return _tenant(row) if row else None


# ---------------------------------------------------------------------------- members

_MEMBER_SELECT = (
    "SELECT m.id AS membership_id, u.id AS user_id, u.email, u.full_name, r.name AS role, "
    "m.status, m.created_at FROM memberships m JOIN users u ON u.id = m.user_id "
    "JOIN roles r ON r.id = m.role_id "
)


def _member(row: Any) -> MemberRow:
    data = dict(row)
    data["email"] = str(data["email"])
    return MemberRow(**data)


async def list_members(
    session: AsyncSession, *, status: str | None, after: uuid.UUID | None, limit: int
) -> list[MemberRow]:
    rows = await _all(
        session,
        _MEMBER_SELECT + "WHERE m.tenant_id = nexus_ctx_tenant() "
        "AND (CAST(:status AS text) IS NULL OR m.status = CAST(:status AS text)) "
        "AND (CAST(:after AS uuid) IS NULL OR m.id > CAST(:after AS uuid)) "
        "ORDER BY m.id LIMIT :limit",
        status=status,
        after=after,
        limit=limit,
    )
    return [_member(r) for r in rows]


async def get_member(session: AsyncSession, membership_id: uuid.UUID) -> MemberRow | None:
    row = await _one(
        session,
        _MEMBER_SELECT + "WHERE m.tenant_id = nexus_ctx_tenant() AND m.id = :id",
        id=membership_id,
    )
    return _member(row) if row else None


async def reactivate_membership(
    session: AsyncSession, *, membership_id: uuid.UUID, role_id: uuid.UUID
) -> None:
    """Invitation acceptance by a former member (migration 0009 checks the invitation)."""
    await session.execute(
        text(
            "UPDATE memberships SET status = 'active', role_id = :r "
            "WHERE id = :id AND tenant_id = nexus_ctx_tenant()"
        ),
        {"id": membership_id, "r": role_id},
    )


# ---------------------------------------------------------------------------- roles


async def list_roles(session: AsyncSession) -> list[RoleListing]:
    rows = await _all(
        session,
        "SELECT r.id, r.name, r.description, r.rank, "
        "coalesce(array_agg(rp.permission ORDER BY rp.permission) "
        "FILTER (WHERE rp.permission IS NOT NULL), '{}') AS permissions "
        "FROM roles r LEFT JOIN role_permissions rp ON rp.role_id = r.id "
        "WHERE r.tenant_id IS NULL OR r.tenant_id = nexus_ctx_tenant() "
        "GROUP BY r.id ORDER BY r.rank DESC, r.name",
    )
    return [
        RoleListing(r["id"], r["name"], r["description"], int(r["rank"]), tuple(r["permissions"]))
        for r in rows
    ]


# ---------------------------------------------------------------------------- invitations

_INVITATION_STATUS = (
    "CASE WHEN i.accepted_at IS NOT NULL THEN 'accepted' "
    "WHEN i.revoked_at IS NOT NULL THEN 'revoked' "
    "WHEN i.expires_at <= now() THEN 'expired' ELSE 'pending' END"
)
_INVITATION_SELECT = (
    "SELECT i.id, i.email, r.name AS role, r.rank AS role_rank, "  # noqa: S608 - constant SQL fragments
    f"{_INVITATION_STATUS} AS status, i.invited_by, i.created_at, i.expires_at, "
    "i.accepted_at, i.revoked_at FROM invitations i JOIN roles r ON r.id = i.role_id "
)


def _invitation(row: Any) -> InvitationRow:
    data = dict(row)
    data["email"] = str(data["email"])
    data["role_rank"] = int(data["role_rank"])
    return InvitationRow(**data)


async def active_member_with_email(session: AsyncSession, email: str) -> bool:
    row = await _one(
        session,
        "SELECT 1 FROM memberships m JOIN users u ON u.id = m.user_id "
        "WHERE m.tenant_id = nexus_ctx_tenant() AND m.status = 'active' AND u.email = :e",
        e=email,
    )
    return row is not None


async def pending_invitations_for(session: AsyncSession, email: str) -> list[InvitationRow]:
    """Not accepted and not revoked (expired ones included), locked for the caller's update."""
    rows = await _all(
        session,
        _INVITATION_SELECT + "WHERE i.tenant_id = nexus_ctx_tenant() AND i.email = :e "
        "AND i.accepted_at IS NULL AND i.revoked_at IS NULL FOR UPDATE OF i",
        e=email,
    )
    return [_invitation(r) for r in rows]


async def insert_invitation(
    session: AsyncSession,
    *,
    invitation_id: uuid.UUID,
    email: str,
    role_id: uuid.UUID,
    digest: bytes,
    invited_by: uuid.UUID,
    expires_at: datetime,
) -> None:
    await session.execute(
        text(
            "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
            "expires_at) VALUES (:id, nexus_ctx_tenant(), :e, :r, :h, :by, :exp)"
        ),
        {
            "id": invitation_id,
            "e": email,
            "r": role_id,
            "h": digest,
            "by": invited_by,
            "exp": expires_at,
        },
    )


async def list_invitations(
    session: AsyncSession, *, status: str | None, after: uuid.UUID | None, limit: int
) -> list[InvitationRow]:
    rows = await _all(
        session,
        "SELECT * FROM ("  # noqa: S608 - constant SQL fragments, bound parameters only
        + _INVITATION_SELECT
        + "WHERE i.tenant_id = nexus_ctx_tenant() "
        "AND (CAST(:after AS uuid) IS NULL OR i.id > CAST(:after AS uuid))) AS v "
        "WHERE CAST(:status AS text) IS NULL OR v.status = CAST(:status AS text) "
        "ORDER BY v.id LIMIT :limit",
        status=status,
        after=after,
        limit=limit,
    )
    return [_invitation(r) for r in rows]


async def get_invitation(session: AsyncSession, invitation_id: uuid.UUID) -> InvitationRow | None:
    row = await _one(
        session,
        _INVITATION_SELECT + "WHERE i.tenant_id = nexus_ctx_tenant() AND i.id = :id",
        id=invitation_id,
    )
    return _invitation(row) if row else None


async def lock_invitation(session: AsyncSession, invitation_id: uuid.UUID) -> InvitationRow | None:
    row = await _one(
        session,
        _INVITATION_SELECT
        + "WHERE i.tenant_id = nexus_ctx_tenant() AND i.id = :id FOR UPDATE OF i",
        id=invitation_id,
    )
    return _invitation(row) if row else None


async def revoke_invitation(session: AsyncSession, invitation_id: uuid.UUID) -> None:
    await session.execute(
        text(
            "UPDATE invitations SET revoked_at = now() WHERE id = :id "
            "AND tenant_id = nexus_ctx_tenant() AND accepted_at IS NULL AND revoked_at IS NULL"
        ),
        {"id": invitation_id},
    )


async def find_invitation_by_hash(session: AsyncSession, digest: bytes) -> InvitationLookup | None:
    """Pre-auth (``app.preauth_invitation_token_hash``): at most the one matching row."""
    row = await _one(
        session,
        "SELECT id, tenant_id, email, role_id, (accepted_at IS NULL AND revoked_at IS NULL "
        "AND expires_at > now()) AS pending FROM invitations WHERE token_hash = :h",
        h=digest,
    )
    if row is None:
        return None
    return InvitationLookup(
        row["id"], row["tenant_id"], str(row["email"]), row["role_id"], bool(row["pending"])
    )


async def accept_invitation(
    session: AsyncSession, *, invitation_id: uuid.UUID, user_id: uuid.UUID, token: str
) -> None:
    """Accept, proving possession of the raw token to PostgreSQL.

    Migration 0009 checks actor = accepted_by, the email, expiry, and assigns accepted_at.
    Migration 0010 requires ``sha256(app.invitation_token) = token_hash`` and clears the setting.
    The setting is transaction-local and bound as a parameter, never interpolated or logged.
    """
    await session.execute(
        text("SELECT set_config('app.invitation_token', :token, true)"), {"token": token}
    )
    await session.execute(
        text(
            "UPDATE invitations SET accepted_at = now(), accepted_by = :u "
            "WHERE id = :id AND tenant_id = nexus_ctx_tenant()"
        ),
        {"id": invitation_id, "u": user_id},
    )


async def tenant_status(session: AsyncSession) -> str | None:
    row = await _one(session, "SELECT status FROM tenants WHERE id = nexus_ctx_tenant()")
    return str(row["status"]) if row else None


# ---------------------------------------------------------------------------- API keys

_KEY_STATUS = (
    "CASE WHEN k.revoked_at IS NOT NULL THEN 'revoked' "
    "WHEN k.expires_at IS NOT NULL AND k.expires_at <= now() THEN 'expired' ELSE 'active' END"
)
_KEY_SELECT = (
    "SELECT k.id, k.name, k.prefix, r.name AS role, r.rank AS role_rank, "  # noqa: S608 - constant SQL fragments
    f"{_KEY_STATUS} AS status, k.created_by, k.created_at, k.expires_at, k.last_used_at, "
    "k.revoked_at FROM api_keys k JOIN roles r ON r.id = k.role_id "
)


def _key(row: Any) -> ApiKeyRow:
    data = dict(row)
    data["role_rank"] = int(data["role_rank"])
    return ApiKeyRow(**data)


async def insert_api_key(
    session: AsyncSession,
    *,
    key_id: uuid.UUID,
    name: str,
    prefix: str,
    digest: bytes,
    role_id: uuid.UUID,
    created_by: uuid.UUID,
    expires_at: datetime | None,
) -> None:
    await session.execute(
        text(
            "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, created_by, "
            "expires_at) VALUES (:id, nexus_ctx_tenant(), :n, :p, :h, :r, :by, :exp)"
        ),
        {
            "id": key_id,
            "n": name,
            "p": prefix,
            "h": digest,
            "r": role_id,
            "by": created_by,
            "exp": expires_at,
        },
    )


async def list_api_keys(
    session: AsyncSession, *, status: str | None, after: uuid.UUID | None, limit: int
) -> list[ApiKeyRow]:
    rows = await _all(
        session,
        "SELECT * FROM ("  # noqa: S608 - constant SQL fragments, bound parameters only
        + _KEY_SELECT
        + "WHERE k.tenant_id = nexus_ctx_tenant() "
        "AND (CAST(:after AS uuid) IS NULL OR k.id > CAST(:after AS uuid))) AS v "
        "WHERE CAST(:status AS text) IS NULL OR v.status = CAST(:status AS text) "
        "ORDER BY v.id LIMIT :limit",
        status=status,
        after=after,
        limit=limit,
    )
    return [_key(r) for r in rows]


async def get_api_key(session: AsyncSession, key_id: uuid.UUID) -> ApiKeyRow | None:
    row = await _one(
        session, _KEY_SELECT + "WHERE k.tenant_id = nexus_ctx_tenant() AND k.id = :id", id=key_id
    )
    return _key(row) if row else None


async def lock_api_key(session: AsyncSession, key_id: uuid.UUID) -> ApiKeyRow | None:
    row = await _one(
        session,
        _KEY_SELECT + "WHERE k.tenant_id = nexus_ctx_tenant() AND k.id = :id FOR UPDATE OF k",
        id=key_id,
    )
    return _key(row) if row else None


async def revoke_api_key(session: AsyncSession, key_id: uuid.UUID) -> bool:
    result = await session.execute(
        text(
            "UPDATE api_keys SET revoked_at = now() "
            "WHERE id = :id AND tenant_id = nexus_ctx_tenant() AND revoked_at IS NULL"
        ),
        {"id": key_id},
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------- operator reset


async def revoke_all_user_sessions(
    session: AsyncSession, *, user_id: uuid.UUID, reason: str
) -> int:
    """Every active session of the user, in every tenant (RLS: ``user_id = app.user_id``)."""
    result = await session.execute(
        text(
            "UPDATE auth_sessions SET revoked_at = now(), revoked_reason = :reason "
            "WHERE user_id = :uid AND revoked_at IS NULL"
        ),
        {"uid": user_id, "reason": reason},
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


async def membership_exists(session: AsyncSession, user_id: uuid.UUID) -> bool:
    row = await _one(
        session,
        "SELECT 1 FROM memberships WHERE tenant_id = nexus_ctx_tenant() AND user_id = :u",
        u=user_id,
    )
    return row is not None


async def revoke_tenant_sessions(
    session: AsyncSession, *, user_id: uuid.UUID | None, reason: str
) -> int:
    """Active sessions in the context tenant: everyone's, or one user's (``user_id``)."""
    result = await session.execute(
        text(
            "UPDATE auth_sessions SET revoked_at = now(), revoked_reason = :reason "
            "WHERE tenant_id = nexus_ctx_tenant() AND revoked_at IS NULL "
            "AND (CAST(:uid AS uuid) IS NULL OR user_id = CAST(:uid AS uuid))"
        ),
        {"uid": user_id, "reason": reason},
    )
    return int(result.rowcount)  # type: ignore[attr-defined]
