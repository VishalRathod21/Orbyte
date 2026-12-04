"""Migration 0009 (ADR-0017): the database ties self-enrolment to an accepted invitation.

Everything here bypasses the service layer and writes as the restricted ``nexus_app`` role
through ``TenantDatabase``, exactly as a buggy code path would.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from typing import Any

import asyncpg
import pytest
from alembic import command
from sqlalchemy import text

from nexus.core.orm import new_uuid7
from nexus.core.tenancy import TenantDatabase
from tests.integration.conftest import PostgresInfo, alembic_config
from tests.integration.helpers import (
    ADMIN,
    FAKE_ARGON2,
    MEMBER,
    OWNER,
    VIEWER,
    Org,
    create_org,
    create_user_in,
    expect_pg,
    invite,
    present_token,
    run,
    tctx,
)

NO_INVITE = "joining an organization requires an accepted invitation"


@pytest.fixture
async def org(app_db: TenantDatabase) -> Org:
    return await create_org(app_db, "bk")


async def _new_user(db: TenantDatabase, org: Org) -> tuple[uuid.UUID, str]:
    """A user row with no membership yet (as during acceptance, before the join)."""
    user_id, email = new_uuid7(), f"u-{secrets.token_hex(4)}@example.com"
    await run(db, tctx(org.tenant_id, user_id),
              "INSERT INTO users (id, email, password_hash) VALUES (:id, :e, :h)",
              id=user_id, e=email, h=FAKE_ARGON2)  # fmt: skip
    return user_id, email


_ACCEPT = "UPDATE invitations SET accepted_at = now(), accepted_by = :u WHERE id = :i"
_JOIN = "INSERT INTO memberships (id, tenant_id, user_id, role_id) VALUES (:id, :t, :u, :r)"


async def _accept_as(
    db: TenantDatabase, ctx: Any, *, u: uuid.UUID, i: uuid.UUID, token: str | None = None
) -> None:
    async with db.scoped(ctx) as s:
        await present_token(s, i, token)
        await s.execute(text(_ACCEPT), {"u": u, "i": i})


async def _accept_and_join(
    db: TenantDatabase, org: Org, user_id: uuid.UUID, invitation: uuid.UUID, role: uuid.UUID
) -> None:
    async with db.scoped(tctx(org.tenant_id, user_id)) as s:
        await present_token(s, invitation)
        await s.execute(text(_ACCEPT), {"u": user_id, "i": invitation})
        await s.execute(text(_JOIN), {"id": new_uuid7(), "t": org.tenant_id, "u": user_id,
                                      "r": role})  # fmt: skip


async def _invitation(owner_conn: asyncpg.Connection, org: Org, invitation: uuid.UUID) -> Any:
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(org.tenant_id))
        return await owner_conn.fetchrow(
            "SELECT accepted_at, accepted_by, revoked_at FROM invitations WHERE id = $1", invitation
        )


async def _owner_tx(owner_conn: asyncpg.Connection, org: Org, sql: str, *args: Any) -> None:
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(org.tenant_id))
        await owner_conn.execute(sql, *args)


# ================================================================== self-enrolment


@pytest.mark.parametrize("role", [OWNER, ADMIN, VIEWER])
async def test_self_insert_without_an_invitation_is_rejected(
    app_db: TenantDatabase, org: Org, role: uuid.UUID
) -> None:
    other = await create_org(app_db, "elsewhere")  # a real user, member somewhere else
    async with expect_pg("42501", NO_INVITE):
        await run(app_db, tctx(org.tenant_id, other.owner_id), _JOIN,
                  id=new_uuid7(), t=org.tenant_id, u=other.owner_id, r=role)  # fmt: skip


async def test_invited_user_joins_with_exactly_the_invited_role(
    app_db: TenantDatabase, org: Org
) -> None:
    user_id, email = await _new_user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, VIEWER)
    async with expect_pg("42501", NO_INVITE):  # the invitation says viewer, not owner
        await _accept_and_join(app_db, org, user_id, invitation, OWNER)
    await _accept_and_join(app_db, org, user_id, invitation, VIEWER)  # the real thing works


async def test_acceptance_in_an_earlier_transaction_cannot_be_reused(
    app_db: TenantDatabase, org: Org
) -> None:
    user_id, email = await _new_user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, MEMBER)
    await _accept_as(app_db, tctx(org.tenant_id, user_id), u=user_id, i=invitation)
    async with expect_pg("42501", NO_INVITE):  # bound to the accepting transaction only
        await run(app_db, tctx(org.tenant_id, user_id), _JOIN,
                  id=new_uuid7(), t=org.tenant_id, u=user_id, r=MEMBER)  # fmt: skip


async def test_self_reactivation_needs_a_new_invitation(
    app_db: TenantDatabase, org: Org, owner_conn: asyncpg.Connection
) -> None:
    user_id, email = await create_user_in(app_db, org.tenant_id, MEMBER)
    await run(app_db, tctx(org.tenant_id, org.owner_id),
              "UPDATE memberships SET status = 'revoked' WHERE user_id = :u AND tenant_id = :t",
              u=user_id, t=org.tenant_id)  # fmt: skip
    reactivate = "UPDATE memberships SET status = 'active' WHERE user_id = :u AND tenant_id = :t"
    async with expect_pg("42501", NO_INVITE):
        await run(app_db, tctx(org.tenant_id, user_id), reactivate, u=user_id, t=org.tenant_id)
    async with expect_pg("42501", "own role"):  # nor a self role change while revoked
        await run(app_db, tctx(org.tenant_id, user_id),
                  "UPDATE memberships SET role_id = :r WHERE user_id = :u AND tenant_id = :t",
                  r=ADMIN, u=user_id, t=org.tenant_id)  # fmt: skip
    # With an invitation, rejoining sets the invited role in the same statement.
    invitation = await invite(app_db, org.tenant_id, email, VIEWER)
    async with app_db.scoped(tctx(org.tenant_id, user_id)) as s:
        await present_token(s, invitation)
        await s.execute(text(_ACCEPT), {"u": user_id, "i": invitation})
        await s.execute(
            text("UPDATE memberships SET status = 'active', role_id = :r "
                 "WHERE user_id = :u AND tenant_id = :t"),
            {"r": VIEWER, "u": user_id, "t": org.tenant_id},
        )  # fmt: skip
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(org.tenant_id))
        row = await owner_conn.fetchrow(
            "SELECT status, role_id FROM memberships WHERE user_id = $1", user_id
        )
    assert row["status"] == "active"
    assert row["role_id"] == VIEWER


async def _found(db: TenantDatabase, role: uuid.UUID) -> None:
    """Signup-like transaction: new tenant + new user + their first membership."""
    tenant_id, user_id = new_uuid7(), new_uuid7()
    async with db.scoped(tctx(tenant_id, user_id)) as s:
        await s.execute(text("INSERT INTO tenants (id, slug, name) VALUES (:id, :s, 'N')"),
                        {"id": tenant_id, "s": f"new-{secrets.token_hex(4)}"})  # fmt: skip
        await s.execute(text("INSERT INTO users (id, email, password_hash) VALUES (:id, :e, :h)"),
                        {"id": user_id, "e": f"f-{secrets.token_hex(4)}@example.com",
                         "h": FAKE_ARGON2})  # fmt: skip
        await s.execute(text(_JOIN), {"id": new_uuid7(), "t": tenant_id, "u": user_id,
                                      "r": role})  # fmt: skip


async def test_founding_owner_only_in_a_brand_new_tenant(app_db: TenantDatabase) -> None:
    async with expect_pg("42501", NO_INVITE):  # a brand-new tenant, but not as owner
        await _found(app_db, MEMBER)
    await _found(app_db, OWNER)  # signup-like: the founding owner works


# ================================================================== invitation lifecycle


async def test_only_the_invited_user_can_accept(app_db: TenantDatabase, org: Org) -> None:
    user_id, _ = await _new_user(app_db, org)
    stranger, _ = await _new_user(app_db, org)
    invitation = await invite(
        app_db, org.tenant_id, f"x-{secrets.token_hex(4)}@example.com", VIEWER
    )
    async with expect_pg("42501", "different email"):
        await _accept_as(app_db, tctx(org.tenant_id, user_id), u=user_id, i=invitation)
    async with expect_pg("42501", "only be accepted by the invited user"):
        await _accept_as(app_db, tctx(org.tenant_id, user_id), u=stranger, i=invitation)
    async with expect_pg("42501", "authenticated user actor"):  # actorless
        await _accept_as(app_db, tctx(org.tenant_id, None), u=user_id, i=invitation)


async def test_expired_invitation_cannot_be_accepted(
    app_db: TenantDatabase, org: Org, owner_conn: asyncpg.Connection
) -> None:
    user_id, email = await _new_user(app_db, org)
    invitation = await invite(app_db, org.tenant_id, email, VIEWER)
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(org.tenant_id))
        await owner_conn.execute(
            "UPDATE invitations SET created_at = now() - interval '2 days', "
            "expires_at = now() - interval '1 day' WHERE id = $1", invitation,
        )  # fmt: skip
    async with expect_pg("42501", "expired"):
        await _accept_as(app_db, tctx(org.tenant_id, user_id), u=user_id, i=invitation)


async def test_accepted_and_revoked_invitations_are_final_for_every_role(
    app_db: TenantDatabase, org: Org, owner_conn: asyncpg.Connection
) -> None:
    user_id, email = await _new_user(app_db, org)
    accepted = await invite(app_db, org.tenant_id, email, VIEWER)
    await _accept_and_join(app_db, org, user_id, accepted, VIEWER)
    before = await _invitation(owner_conn, org, accepted)
    # (app SQL with :named params, owner SQL with $n params)
    attempts = [
        ("UPDATE invitations SET accepted_at = NULL, accepted_by = NULL WHERE id = :i",
         "UPDATE invitations SET accepted_at = NULL, accepted_by = NULL WHERE id = $1"),
        ("UPDATE invitations SET revoked_at = now() WHERE id = :i",
         "UPDATE invitations SET revoked_at = now() WHERE id = $1"),
        ("UPDATE invitations SET accepted_by = :o WHERE id = :i",
         "UPDATE invitations SET accepted_by = $2 WHERE id = $1"),
        ("UPDATE invitations SET accepted_at = now() - interval '1 hour' WHERE id = :i",
         "UPDATE invitations SET accepted_at = now() - interval '1 hour' WHERE id = $1"),
    ]  # fmt: skip
    for app_sql, owner_sql in attempts:
        async with expect_pg("42501", "no longer pending"):
            await run(app_db, tctx(org.tenant_id, org.owner_id), app_sql,
                      i=accepted, o=org.owner_id)  # fmt: skip
        args = (accepted, org.owner_id) if "$2" in owner_sql else (accepted,)
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="no longer pending"):
            await _owner_tx(owner_conn, org, owner_sql, *args)  # the trusted migration role too
    assert await _invitation(owner_conn, org, accepted) == before
    # A revoked invitation can't be accepted.
    other_user, other_email = await _new_user(app_db, org)
    revoked = await invite(app_db, org.tenant_id, other_email, VIEWER)
    await run(app_db, tctx(org.tenant_id, org.owner_id),
              "UPDATE invitations SET revoked_at = now() WHERE id = :i", i=revoked)  # fmt: skip
    async with expect_pg("42501", "no longer pending"):
        await _accept_as(app_db, tctx(org.tenant_id, other_user), u=other_user, i=revoked)


async def test_revocation_requires_authority_over_the_invited_role(
    app_db: TenantDatabase, org: Org
) -> None:
    member_id, _ = await create_user_in(app_db, org.tenant_id, MEMBER)
    admin_id, _ = await create_user_in(app_db, org.tenant_id, ADMIN)
    owner_invite = await invite(
        app_db, org.tenant_id, f"o-{secrets.token_hex(4)}@example.com", OWNER
    )
    revoke = "UPDATE invitations SET revoked_at = now() WHERE id = :i"
    async with expect_pg("42501", "insufficient authority to revoke"):
        await run(app_db, tctx(org.tenant_id, member_id), revoke, i=org.invitation_id)
    async with expect_pg("42501", "insufficient authority to revoke"):
        await run(app_db, tctx(org.tenant_id, admin_id), revoke, i=owner_invite)
    async with expect_pg("42501", "authenticated user actor"):
        await run(app_db, tctx(org.tenant_id, None), revoke, i=org.invitation_id)
    await run(app_db, tctx(org.tenant_id, admin_id), revoke, i=org.invitation_id)  # member role
    await run(app_db, tctx(org.tenant_id, org.owner_id), revoke, i=owner_invite)


# ================================================================== catalog & upgrade


async def test_clean_database_has_the_lifecycle_trigger(owner_conn: asyncpg.Connection) -> None:
    trigger = await owner_conn.fetchrow(
        "SELECT tgenabled::text AS tgenabled, pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgname = 'trg_invitations_lifecycle'"
    )
    assert trigger is not None
    assert trigger["tgenabled"] == "O"
    assert (
        "BEFORE UPDATE OF accepted_at, accepted_by, revoked_at ON public.invitations"
        in (trigger["def"])
    )
    for function in ("nexus_invitation_lifecycle()", "nexus_membership_invariants()"):
        executable = await owner_conn.fetchval(
            f"SELECT has_function_privilege('nexus_app', 'public.{function}', 'EXECUTE')"
        )
        assert executable is False, function


class _RollBack(Exception):  # noqa: N818 - control flow, not an error
    pass


async def test_upgrade_from_0008_closes_the_self_enrolment_gap(
    app_db: TenantDatabase, org: Org, migrated_postgres: PostgresInfo
) -> None:
    outsider = await create_org(app_db, "outsider")
    params = {"id": new_uuid7(), "t": org.tenant_id, "u": outsider.owner_id, "r": OWNER}
    cfg = alembic_config(migrated_postgres.owner_url)
    await asyncio.to_thread(command.downgrade, cfg, "0008")
    try:
        # Pre-0009 gap (rolled back): a user context could self-insert as owner anywhere.
        inserted = -1
        try:
            async with app_db.scoped(tctx(org.tenant_id, outsider.owner_id)) as s:
                inserted = int((await s.execute(text(_JOIN), params)).rowcount)  # type: ignore[attr-defined]
                raise _RollBack
        except _RollBack:
            pass
        assert inserted == 1
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    async with expect_pg("42501", NO_INVITE):
        await run(app_db, tctx(org.tenant_id, outsider.owner_id), _JOIN, **params)
