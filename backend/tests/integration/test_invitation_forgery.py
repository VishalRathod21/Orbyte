"""Step 7 security review: can the invitation-acceptance capability be forged? (0009 + 0010)

Every attempt runs as the restricted runtime role ``nexus_app`` through ``TenantDatabase``, the
exact production gateway, with the service layer bypassed: the database alone must refuse.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from typing import Any

import asyncpg
import pytest
from alembic import command
from sqlalchemy import text

from nexus.core.orm import new_uuid7
from nexus.core.tenancy import ActorType, TenantContext, TenantDatabase
from tests.integration.conftest import PostgresInfo, alembic_config
from tests.integration.helpers import (
    ADMIN,
    FAKE_ARGON2,
    INVITE_TOKENS,
    MEMBER,
    OWNER,
    VIEWER,
    Org,
    create_org,
    create_user_in,
    expect_pg,
    invite,
    run,
    tctx,
    values,
)

NO_INVITE = "joining an organization requires an accepted invitation"
NO_TOKEN = "invitation token required"
ACCEPT = "UPDATE invitations SET accepted_at = now(), accepted_by = :u WHERE id = :i"
JOIN = "INSERT INTO memberships (id, tenant_id, user_id, role_id) VALUES (:id, :t, :u, :r)"


@pytest.fixture
async def org(app_db: TenantDatabase) -> Org:
    return await create_org(app_db, "forge")


async def _user(db: TenantDatabase, org: Org, email: str | None = None) -> tuple[uuid.UUID, str]:
    user_id, email = new_uuid7(), email or f"v-{secrets.token_hex(4)}@example.com"
    await run(db, tctx(org.tenant_id, user_id),
              "INSERT INTO users (id, email, password_hash) VALUES (:id, :e, :h)",
              id=user_id, e=email, h=FAKE_ARGON2)  # fmt: skip
    return user_id, email


async def _attempt(
    db: TenantDatabase, ctx: TenantContext, *statements: tuple[str, dict[str, Any]]
) -> None:
    async with db.scoped(ctx) as s:
        for sql, params in statements:
            await s.execute(text(sql), params)


def _token(value: str) -> tuple[str, dict[str, Any]]:
    return "SELECT set_config('app.invitation_token', :t, true)", {"t": value}


async def _membership(owner_conn: asyncpg.Connection, org: Org, user_id: uuid.UUID) -> Any:
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(org.tenant_id))
        return await owner_conn.fetchrow(
            "SELECT status, role_id FROM memberships WHERE tenant_id = $1 AND user_id = $2",
            org.tenant_id, user_id,
        )  # fmt: skip


# ================================================================== 1-3: no invitation


async def test_1_create_membership_without_invitation(app_db: TenantDatabase, org: Org) -> None:
    outsider = await create_org(app_db, "outsider")
    for role in (OWNER, ADMIN, VIEWER):
        async with expect_pg("42501", NO_INVITE):
            await run(app_db, tctx(org.tenant_id, outsider.owner_id), JOIN,
                      id=new_uuid7(), t=org.tenant_id, u=outsider.owner_id, r=role)  # fmt: skip


async def test_2_promote_existing_membership_without_invitation(
    app_db: TenantDatabase, org: Org, owner_conn: asyncpg.Connection
) -> None:
    admin_id, admin_email = await create_user_in(app_db, org.tenant_id, ADMIN)
    promote = "UPDATE memberships SET role_id = :r WHERE tenant_id = :t AND user_id = :u"
    async with expect_pg("42501", "own role"):
        await run(app_db, tctx(org.tenant_id, admin_id), promote,
                  r=OWNER, t=org.tenant_id, u=admin_id)  # fmt: skip
    # Even holding a genuine owner invitation (with its token), an ACTIVE member can't use it to
    # promote themselves: the exception covers joining/rejoining only.
    owner_invite = await invite(app_db, org.tenant_id, admin_email, OWNER)
    async with expect_pg("42501", "own role"):
        await _attempt(
            app_db, tctx(org.tenant_id, admin_id),
            _token(INVITE_TOKENS[owner_invite]),
            (ACCEPT, {"u": admin_id, "i": owner_invite}),
            (promote, {"r": OWNER, "t": org.tenant_id, "u": admin_id}),
        )  # fmt: skip
    assert (await _membership(owner_conn, org, admin_id))["role_id"] == ADMIN


async def test_3_reinstate_removed_membership_without_invitation(
    app_db: TenantDatabase, org: Org, owner_conn: asyncpg.Connection
) -> None:
    user_id, _ = await create_user_in(app_db, org.tenant_id, MEMBER)
    await run(app_db, tctx(org.tenant_id, org.owner_id),
              "UPDATE memberships SET status = 'revoked' WHERE tenant_id = :t AND user_id = :u",
              t=org.tenant_id, u=user_id)  # fmt: skip
    for sql in (
        "UPDATE memberships SET status = 'active' WHERE tenant_id = :t AND user_id = :u",
        "UPDATE memberships SET status = 'active', role_id = :r WHERE tenant_id = :t "
        "AND user_id = :u",
    ):
        async with expect_pg("42501", NO_INVITE):
            await run(app_db, tctx(org.tenant_id, user_id), sql, t=org.tenant_id, u=user_id,
                      r=ADMIN)  # fmt: skip
    assert (await _membership(owner_conn, org, user_id))["status"] == "revoked"


# ================================================================== 4-6


async def test_4_accept_another_users_invitation(app_db: TenantDatabase, org: Org) -> None:
    victim_id, victim_email = await _user(app_db, org)
    attacker_id, _ = await _user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, victim_email, ADMIN)
    token = INVITE_TOKENS[invitation]  # even WITH the stolen token
    async with expect_pg("42501", "different email"):  # attacker accepts for themselves
        await _attempt(app_db, tctx(org.tenant_id, attacker_id), _token(token),
                       (ACCEPT, {"u": attacker_id, "i": invitation}))  # fmt: skip
    async with expect_pg("42501", "only be accepted by the invited user"):  # ... or as the victim
        await _attempt(app_db, tctx(org.tenant_id, attacker_id), _token(token),
                       (ACCEPT, {"u": victim_id, "i": invitation}))  # fmt: skip
    async with expect_pg("42501", NO_INVITE):  # no acceptance => no membership
        await run(app_db, tctx(org.tenant_id, attacker_id), JOIN,
                  id=new_uuid7(), t=org.tenant_id, u=attacker_id, r=ADMIN)  # fmt: skip


async def test_5_role_different_from_the_invited_role(app_db: TenantDatabase, org: Org) -> None:
    user_id, email = await _user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, VIEWER)
    for role in (OWNER, ADMIN, MEMBER):
        async with expect_pg("42501", NO_INVITE):
            await _attempt(
                app_db, tctx(org.tenant_id, user_id),
                _token(INVITE_TOKENS[invitation]),
                (ACCEPT, {"u": user_id, "i": invitation}),
                (JOIN, {"id": new_uuid7(), "t": org.tenant_id, "u": user_id, "r": role}),
            )  # fmt: skip


async def test_6_api_key_principal_cannot_use_the_exception(
    app_db: TenantDatabase, org: Org
) -> None:
    user_id, email = await _user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, VIEWER)
    key_ctx = TenantContext(tenant_id=org.tenant_id, actor_type=ActorType.API_KEY)
    async with expect_pg("42501", "authenticated user actor"):
        await _attempt(app_db, key_ctx, _token(INVITE_TOKENS[invitation]),
                       (ACCEPT, {"u": user_id, "i": invitation}))  # fmt: skip
    async with expect_pg("42501", "authenticated user actor"):
        join = {"id": new_uuid7(), "t": org.tenant_id, "u": user_id, "r": VIEWER}
        await _attempt(app_db, key_ctx, (JOIN, join))


# ================================================================== 7: manufacturing the capability


async def test_7_acceptance_context_cannot_be_manufactured(
    app_db: TenantDatabase, org: Org, owner_conn: asyncpg.Connection
) -> None:
    """The actor setting (app.user_id) is chosen by application code, so it proves nothing. The
    raw token, which only the invitee was given, is what 0010 checks."""
    user_id, email = await _user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, MEMBER)
    other_invite = await invite(app_db, org.tenant_id, f"o-{secrets.token_hex(4)}@example.com",
                                MEMBER)  # fmt: skip
    owner_ctx = tctx(org.tenant_id, org.owner_id)
    hash_sql = "SELECT token_hash FROM invitations WHERE id = :i"
    stored = await values(app_db, owner_ctx, hash_sql, i=invitation)
    forged_values = [
        None,  # no token at all: the 0009 forgery
        "",
        "A" * 43,  # well-formed but wrong
        INVITE_TOKENS[other_invite],  # a real token, for another invitation
        bytes(stored[0]).hex(),  # the stored hash itself (readable by nexus_app)
        "\\x" + bytes(stored[0]).hex(),
        INVITE_TOKENS[invitation] + " ",  # near misses
        INVITE_TOKENS[invitation].upper(),
    ]
    ctx = tctx(org.tenant_id, user_id)
    for value in forged_values:
        steps = ([] if value is None else [_token(value)]) + [
            (ACCEPT, {"u": user_id, "i": invitation}),
            (JOIN, {"id": new_uuid7(), "t": org.tenant_id, "u": user_id, "r": MEMBER}),
        ]
        async with expect_pg("42501", NO_TOKEN):
            await _attempt(app_db, ctx, *steps)
    # A token set in an EARLIER transaction does not carry over (transaction-local).
    await _attempt(app_db, ctx, _token(INVITE_TOKENS[invitation]))
    async with expect_pg("42501", NO_TOKEN):
        await _attempt(app_db, ctx, (ACCEPT, {"u": user_id, "i": invitation}))
    assert await _membership(owner_conn, org, user_id) is None
    # The genuine flow still works, and the trigger clears the token after use.
    async with app_db.scoped(ctx) as s:
        token_sql, token_params = _token(INVITE_TOKENS[invitation])
        await s.execute(text(token_sql), token_params)
        await s.execute(text(ACCEPT), {"u": user_id, "i": invitation})
        left = (
            await s.execute(text("SELECT current_setting('app.invitation_token', true)"))
        ).scalar()
        await s.execute(text(JOIN), {"id": new_uuid7(), "t": org.tenant_id, "u": user_id,
                                     "r": MEMBER})  # fmt: skip
    assert left == ""
    assert (await _membership(owner_conn, org, user_id))["status"] == "active"


async def test_7b_no_runtime_path_around_the_triggers(app_db: TenantDatabase, org: Org) -> None:
    user_id, email = await _user(app_db, org)
    ctx = tctx(org.tenant_id, user_id)
    # Pre-accepted rows: accepted_at/accepted_by are not insertable by nexus_app at all.
    async with expect_pg("42501", "permission denied"):
        await run(app_db, tctx(org.tenant_id, org.owner_id),
                  "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
                  "expires_at, accepted_at, accepted_by) VALUES (:id, :t, :e, :r, :h, :by, "
                  "now() + interval '1 day', now(), :u)",
                  id=new_uuid7(), t=org.tenant_id, e=email, r=OWNER,
                  h=hashlib.sha256(b"x").digest(), by=org.owner_id, u=user_id)  # fmt: skip
    # The trigger functions can't be invoked directly: nexus_app holds no EXECUTE on them (and
    # PostgreSQL only runs trigger-returning functions as triggers anyway).
    for function in ("nexus_invitation_lifecycle()", "nexus_membership_invariants()"):
        allowed = await values(
            app_db, ctx, "SELECT has_function_privilege(current_user, :f, 'EXECUTE')",
            f=f"public.{function}",
        )  # fmt: skip
        assert allowed == [False], function
    # Triggers can't be switched off by the runtime role.
    for sql in (
        "SET LOCAL session_replication_role = replica",
        "ALTER TABLE invitations DISABLE TRIGGER trg_invitations_lifecycle",
        "ALTER TABLE memberships DISABLE TRIGGER trg_memberships_zz_invariants",
    ):
        async with expect_pg("42501"):
            await run(app_db, ctx, sql)


async def test_7c_a_non_member_cannot_issue_itself_an_invitation(
    app_db: TenantDatabase, org: Org
) -> None:
    user_id, email = await _user(app_db, org)
    async with expect_pg("42501", "members:manage"):
        await run(app_db, tctx(org.tenant_id, user_id),
                  "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
                  "expires_at) VALUES (:id, :t, :e, :r, :h, :by, now() + interval '1 day')",
                  id=new_uuid7(), t=org.tenant_id, e=email, r=OWNER,
                  h=hashlib.sha256(b"mine").digest(), by=org.owner_id)  # fmt: skip


class _RollBack(Exception):  # noqa: N818 - control flow, not an error
    pass


async def test_upgrade_from_0009_closes_tokenless_acceptance(
    app_db: TenantDatabase, org: Org, migrated_postgres: PostgresInfo
) -> None:
    user_id, email = await _user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, MEMBER)
    cfg = alembic_config(migrated_postgres.owner_url)
    await asyncio.to_thread(command.downgrade, cfg, "0009")
    try:
        accepted = -1
        try:  # Pre-0010 gap (rolled back): accepted with no token at all.
            async with app_db.scoped(tctx(org.tenant_id, user_id)) as s:
                result = await s.execute(text(ACCEPT), {"u": user_id, "i": invitation})
                accepted = int(result.rowcount)  # type: ignore[attr-defined]
                raise _RollBack
        except _RollBack:
            pass
        assert accepted == 1
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    async with expect_pg("42501", NO_TOKEN):
        await _attempt(app_db, tctx(org.tenant_id, user_id),
                       (ACCEPT, {"u": user_id, "i": invitation}))  # fmt: skip
