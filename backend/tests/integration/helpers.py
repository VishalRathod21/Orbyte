"""Shared real-PostgreSQL helpers for identity/audit integration tests.

Data is created through ``TenantDatabase`` as the restricted ``nexus_app`` role, exactly the way
application flows will (e.g. signup = one transaction in the new tenant + new user's context).
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nexus.core.orm import new_uuid7
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext, TenantDatabase

OWNER = uuid.UUID("00000000-0000-7000-8000-000000000101")
ADMIN = uuid.UUID("00000000-0000-7000-8000-000000000102")
DEVELOPER = uuid.UUID("00000000-0000-7000-8000-000000000103")
MEMBER = uuid.UUID("00000000-0000-7000-8000-000000000104")
APPROVER = uuid.UUID("00000000-0000-7000-8000-000000000105")
VIEWER = uuid.UUID("00000000-0000-7000-8000-000000000106")

# Not a real hash: a syntactically valid Argon2id PHC string for constraint purposes.
FAKE_ARGON2 = "$argon2id$v=19$m=19456,t=2,p=1$dGVzdHNhbHQ$dGVzdGhhc2h0ZXN0aGFzaA"


def sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


@asynccontextmanager
async def expect_pg(state: str, match: str | None = None) -> AsyncIterator[None]:
    with pytest.raises(DBAPIError) as info:
        yield
    assert sqlstate(info.value) == state, f"expected SQLSTATE {state}, got {info.value}"
    if match:
        assert re.search(match, str(info.value)), str(info.value)


def tctx(tenant: uuid.UUID, user: uuid.UUID | None) -> TenantContext:
    if user is None:
        # Actorless runtime context (an approved elevated purpose): RLS still applies, and
        # migration 0007 forbids it any membership or role-assignment change.
        return TenantContext(
            tenant_id=tenant, actor_type=ActorType.SYSTEM, purpose=SystemPurpose.AUTH_REFRESH
        )
    return TenantContext(tenant_id=tenant, user_id=user)


async def run(db: TenantDatabase, ctx: TenantContext, sql: str, **params: Any) -> Any:
    async with db.scoped(ctx) as s:
        return await s.execute(text(sql), params)


async def values(db: TenantDatabase, ctx: TenantContext, sql: str, **params: Any) -> list[Any]:
    async with db.scoped(ctx) as s:
        return list((await s.execute(text(sql), params)).scalars().all())


def unique(label: str) -> str:
    return f"{label}-{secrets.token_hex(4)}"


def api_prefix() -> str:
    return secrets.token_hex(6)  # 12 alphanumeric chars


@dataclass
class Org:
    tenant_id: uuid.UUID
    slug: str
    owner_id: uuid.UUID
    owner_email: str
    session_id: uuid.UUID
    token_id: uuid.UUID
    token_hash: bytes
    invitation_id: uuid.UUID
    invitation_hash: bytes
    api_key_id: uuid.UUID
    api_key_prefix: str


async def _active_owner(db: TenantDatabase, tenant_id: uuid.UUID) -> uuid.UUID:
    """Any active owner of the tenant (read in a tenant context; a throwaway user id is fine)."""
    owners = await values(
        db,
        tctx(tenant_id, new_uuid7()),
        "SELECT user_id FROM memberships WHERE tenant_id = :t AND role_id = :r "
        "AND status = 'active' ORDER BY created_at LIMIT 1",
        t=tenant_id, r=OWNER,
    )  # fmt: skip
    assert owners, "tenant has no active owner"
    return uuid.UUID(str(owners[0]))


# Raw invitation tokens by invitation id (the database only ever stores their SHA-256).
INVITE_TOKENS: dict[uuid.UUID, str] = {}


async def present_token(s: Any, invitation_id: uuid.UUID, token: str | None = None) -> None:
    """Prove possession of the invitation token for this transaction (migration 0010)."""
    await s.execute(
        text("SELECT set_config('app.invitation_token', :t, true)"),
        {"t": INVITE_TOKENS[invitation_id] if token is None else token},
    )


async def invite(
    db: TenantDatabase, tenant_id: uuid.UUID, email: str, role_id: uuid.UUID
) -> uuid.UUID:
    """An owner of the tenant invites ``email`` (the restricted role, owner's context)."""
    invitation_id = new_uuid7()
    token = secrets.token_urlsafe(32)
    INVITE_TOKENS[invitation_id] = token
    await run(
        db,
        tctx(tenant_id, await _active_owner(db, tenant_id)),
        "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
        "expires_at) SELECT :id, :t, :e, :r, :h, m.user_id, now() + interval '1 day' "
        "FROM memberships m WHERE m.tenant_id = :t AND m.user_id = nexus_ctx_user()",
        id=invitation_id, t=tenant_id, e=email, r=role_id,
        h=hashlib.sha256(token.encode()).digest(),
    )  # fmt: skip
    return invitation_id


async def _accept(s: Any, invitation_id: uuid.UUID, tenant_id: uuid.UUID, user_id: uuid.UUID,
                  role_id: uuid.UUID) -> None:  # fmt: skip
    """Like invitation acceptance (0009/0010): token, accept, then the membership, same tx."""
    await present_token(s, invitation_id)
    await s.execute(
        text("UPDATE invitations SET accepted_at = now(), accepted_by = :u WHERE id = :i"),
        {"u": user_id, "i": invitation_id},
    )
    await s.execute(
        text("INSERT INTO memberships (id, tenant_id, user_id, role_id) VALUES (:id, :t, :u, :r)"),
        {"id": new_uuid7(), "t": tenant_id, "u": user_id, "r": role_id},
    )


async def create_user_in(
    db: TenantDatabase, tenant_id: uuid.UUID, role_id: uuid.UUID, status: str = "active"
) -> tuple[uuid.UUID, str]:
    """A new user joins through an invitation: context = (tenant, the new user)."""
    user_id = new_uuid7()
    email = f"{unique('user')}@example.com"
    invitation_id = await invite(db, tenant_id, email, role_id) if status == "active" else None
    async with db.scoped(tctx(tenant_id, user_id)) as s:
        await s.execute(
            text("INSERT INTO users (id, email, password_hash) VALUES (:id, :e, :h)"),
            {"id": user_id, "e": email, "h": FAKE_ARGON2},
        )
        if invitation_id is not None:
            await _accept(s, invitation_id, tenant_id, user_id, role_id)
        else:  # a non-active membership grants nothing, so 0009 doesn't require an invitation
            await s.execute(
                text(
                    "INSERT INTO memberships (id, tenant_id, user_id, role_id, status) "
                    "VALUES (:id, :t, :u, :r, :st)"
                ),
                {"id": new_uuid7(), "t": tenant_id, "u": user_id, "r": role_id, "st": status},
            )
    return user_id, email


async def add_membership(
    db: TenantDatabase, tenant_id: uuid.UUID, user_id: uuid.UUID, role_id: uuid.UUID
) -> None:
    """An existing user joins through an invitation (self-insert; migrations 0007/0009)."""
    emails = await values(db, tctx(tenant_id, user_id), "SELECT email FROM users WHERE id = :u",
                          u=user_id)  # fmt: skip
    invitation_id = await invite(db, tenant_id, str(emails[0]), role_id)
    async with db.scoped(tctx(tenant_id, user_id)) as s:
        await _accept(s, invitation_id, tenant_id, user_id, role_id)


async def create_org(db: TenantDatabase, label: str) -> Org:
    """Signup-like flow: one transaction in the context of the new tenant + new owner."""
    tenant_id, owner_id = new_uuid7(), new_uuid7()
    slug, email = unique(label), f"{unique(label)}@example.com"
    session_id, token_id, invitation_id, key_id = (new_uuid7() for _ in range(4))
    token_hash = hashlib.sha256(secrets.token_bytes(32)).digest()
    invitation_hash = hashlib.sha256(secrets.token_bytes(32)).digest()
    prefix = api_prefix()
    async with db.scoped(tctx(tenant_id, owner_id)) as s:
        stmts: list[tuple[str, dict[str, Any]]] = [
            ("INSERT INTO tenants (id, slug, name) VALUES (:id, :slug, :name)",
             {"id": tenant_id, "slug": slug, "name": label.upper()}),
            ("INSERT INTO users (id, email, password_hash, full_name) VALUES (:id, :e, :h, :n)",
             {"id": owner_id, "e": email, "h": FAKE_ARGON2, "n": f"{label} owner"}),
            ("INSERT INTO memberships (id, tenant_id, user_id, role_id) VALUES (:id, :t, :u, :r)",
             {"id": new_uuid7(), "t": tenant_id, "u": owner_id, "r": OWNER}),
            ("INSERT INTO auth_sessions (id, tenant_id, user_id, expires_at) "
             "VALUES (:id, :t, :u, now() + interval '1 day')",
             {"id": session_id, "t": tenant_id, "u": owner_id}),
            ("INSERT INTO refresh_tokens (id, tenant_id, session_id, token_hash, expires_at) "
             "VALUES (:id, :t, :s, :h, now() + interval '1 day')",
             {"id": token_id, "t": tenant_id, "s": session_id, "h": token_hash}),
            ("INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
             "expires_at) VALUES (:id, :t, :e, :r, :h, :by, now() + interval '7 days')",
             {"id": invitation_id, "t": tenant_id, "e": f"{unique('invitee')}@example.com",
              "r": MEMBER, "h": invitation_hash, "by": owner_id}),
            ("INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, created_by) "
             "VALUES (:id, :t, 'ci key', :p, :h, :r, :by)",
             {"id": key_id, "t": tenant_id, "p": prefix, "h": secrets.token_bytes(32),
              "r": DEVELOPER, "by": owner_id}),
        ]  # fmt: skip
        for sql, params in stmts:
            await s.execute(text(sql), params)
    return Org(
        tenant_id, slug, owner_id, email, session_id, token_id, token_hash,
        invitation_id, invitation_hash, key_id, prefix,
    )  # fmt: skip
