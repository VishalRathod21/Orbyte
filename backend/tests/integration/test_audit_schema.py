"""Migration 0005 security tests: append-only audit_log, RLS, grants, constraints, ADR-0013.

Tenant-scoped statements run as ``nexus_app`` through ``TenantDatabase``. "No context" cases use a
raw ``nexus_app`` asyncpg connection, the exact state of a transaction with no tenant context.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from nexus.core.orm import new_uuid7
from nexus.core.tenancy import PreauthLookup, TenantDatabase
from tests.integration.conftest import PostgresInfo, alembic_config, allow_retention_downgrade
from tests.integration.helpers import (
    MEMBER,
    VIEWER,
    Org,
    create_org,
    create_user_in,
    expect_pg,
    run,
    tctx,
    values,
)

INSERT_AUDIT = (
    "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, action, outcome, request_id, "
    "details) VALUES (:id, :tenant, :actor_type, :actor, :action, :outcome, :rid, "
    "CAST(:details AS jsonb))"
)
INSERT_AUDIT_RAW = (
    "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, action, outcome, details) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)"
)


def audit_params(org: Org, **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "id": new_uuid7(),
        "tenant": org.tenant_id,
        "actor_type": "user",
        "actor": org.owner_id,
        "action": "member.role_changed",
        "outcome": "success",
        "rid": secrets.token_hex(8),
        "details": json.dumps({"from": "member", "to": "viewer"}),
    }
    params.update(overrides)
    return params


async def write_event(db: TenantDatabase, org: Org, **overrides: Any) -> uuid.UUID:
    params = audit_params(org, **overrides)
    await run(db, tctx(org.tenant_id, org.owner_id), INSERT_AUDIT, **params)
    return uuid.UUID(str(params["id"]))


@pytest.fixture
async def app_conn(migrated_postgres: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    """Raw runtime-role connection: no tenant context, no pre-auth setting."""
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.dsn("nexus_app", pg.app_password))
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def two_orgs(app_db: TenantDatabase) -> tuple[Org, Org]:
    return await create_org(app_db, "audit-a"), await create_org(app_db, "audit-b")


async def _alembic(fn: Callable[[Config, str], None], cfg: Config, revision: str) -> None:
    await asyncio.to_thread(fn, cfg, revision)  # env.py calls asyncio.run()


# ============================================================================ catalog


async def test_audit_log_rls_enabled_and_forced(owner_conn: asyncpg.Connection) -> None:
    row = await owner_conn.fetchrow(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE oid = 'public.audit_log'::regclass"
    )
    assert row is not None
    assert (row["relrowsecurity"], row["relforcerowsecurity"]) == (True, True)
    policies = await owner_conn.fetch(
        "SELECT policyname, cmd, roles FROM pg_policies WHERE tablename = 'audit_log'"
    )
    # Only SELECT and INSERT policies exist for every role but the retention definer role
    # (Milestone 4.1): its DELETE (after the retention period) and UPDATE (failed sign-in e-mail
    # pseudonymisation) policies, reachable only inside the purge functions; the append-only
    # trigger still refuses both for everyone else.
    others = [p for p in policies if list(p["roles"]) != ["nexus_retention"]]
    assert {p["cmd"] for p in others} <= {"SELECT", "INSERT"}
    assert {(p["policyname"], p["cmd"]) for p in policies} == {
        ("audit_log_retention_select", "SELECT"),
        ("audit_log_retention_delete", "DELETE"),
        ("audit_log_retention_update", "UPDATE"),
        ("audit_log_retention_insert", "INSERT"),
        ("audit_log_select", "SELECT"),
        ("audit_log_insert", "INSERT"),
        # M2 (migration 0011, ADR-0020 §7): the reconciler and ledger roles' policies. All are
        # INSERT/SELECT; the restrictive ones narrow those roles, M1's two are unchanged.
        ("audit_log_insert_gateway_roles", "INSERT"),
        ("audit_log_insert_recon_scope", "INSERT"),
        ("audit_log_insert_ledger_scope", "INSERT"),
        ("audit_log_select_recon_scope", "SELECT"),
    }


async def test_audit_log_indexes(owner_conn: asyncpg.Connection) -> None:
    rows = await owner_conn.fetch("SELECT indexname FROM pg_indexes WHERE tablename = 'audit_log'")
    assert {r["indexname"] for r in rows} == {
        "audit_log_pkey",
        "ix_audit_log_tenant_created",
        "ix_audit_log_tenant_action_created",
        "ix_audit_log_tenant_actor_created",
        "ix_audit_log_request_id",
        "ix_audit_log_preauth_created",
        # Milestone 4.1: failed sign-ins still holding a plaintext e-mail (pseudonymised by the
        # retention sweep).
        "ix_audit_log_failed_login_email",
    }


async def test_app_role_grants_are_select_and_column_insert_only(
    owner_conn: asyncpg.Connection,
) -> None:
    def has(privilege: str) -> Any:
        return owner_conn.fetchval(
            "SELECT has_table_privilege('nexus_app', 'public.audit_log', $1)", privilege
        )

    assert await has("SELECT") is True
    for denied in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
        assert await has(denied) is False, denied
    insertable = await owner_conn.fetch(
        "SELECT attname FROM pg_attribute WHERE attrelid = 'public.audit_log'::regclass "
        "AND attnum > 0 AND NOT attisdropped "
        "AND has_column_privilege('nexus_app', attrelid, attnum, 'INSERT')"
    )
    assert {r["attname"] for r in insertable} == {
        "id",
        "tenant_id",
        "actor_type",
        "actor_id",
        "session_id",
        "action",
        "resource_type",
        "resource_id",
        "outcome",
        "request_id",
        "ip",
        "user_agent",
        "details",
    }  # fmt: skip  -- created_at is server-assigned only
    assert not await owner_conn.fetchval(
        "SELECT has_function_privilege('nexus_app', "
        "'public.nexus_audit_log_append_only()', 'EXECUTE')"
    )


# ============================================================================ tenant isolation


async def test_tenant_reads_its_own_events_only(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    event_a = await write_event(app_db, a)
    event_b = await write_event(app_db, b)
    seen_by_a = await values(app_db, tctx(a.tenant_id, a.owner_id), "SELECT id FROM audit_log")
    seen_by_b = await values(app_db, tctx(b.tenant_id, b.owner_id), "SELECT id FROM audit_log")
    assert seen_by_a == [event_a]
    assert seen_by_b == [event_b]


async def test_cross_tenant_insert_rejected(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    async with expect_pg("42501", "row-level security"):
        await run(app_db, tctx(a.tenant_id, a.owner_id), INSERT_AUDIT,
                  **audit_params(a, tenant=b.tenant_id))  # fmt: skip


async def test_event_for_nonexistent_tenant_rejected(app_db: TenantDatabase) -> None:
    ghost = new_uuid7()
    params = {"id": new_uuid7(), "tenant": ghost, "actor_type": "system", "actor": None,
              "action": "tenant.created", "outcome": "success", "rid": None,
              "details": "{}"}  # fmt: skip
    async with expect_pg("23503", "audit_log_tenant_id_fkey"):
        await run(app_db, tctx(ghost, None), INSERT_AUDIT, **params)


# ============================================================================ missing / bad context


async def test_missing_context_sees_no_events(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], app_conn: asyncpg.Connection
) -> None:
    await write_event(app_db, two_orgs[0])
    assert await app_conn.fetchval("SELECT count(*) FROM audit_log") == 0
    async with app_db.preauth(PreauthLookup.login_email("nobody@example.invalid")) as s:
        assert (await s.execute(text("SELECT count(*) FROM audit_log"))).scalar() == 0


@pytest.mark.parametrize("bogus", ["", "garbage", "' OR 1=1 --", "%", str(uuid.uuid4())])
async def test_malformed_or_foreign_context_sees_no_events(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], bogus: str
) -> None:
    a = two_orgs[0]
    await write_event(app_db, a)
    async with app_db.scoped(tctx(a.tenant_id, a.owner_id)) as s:
        await s.execute(text("SELECT set_config('app.tenant_id', :v, true)"), {"v": bogus})
        assert (await s.execute(text("SELECT count(*) FROM audit_log"))).scalar() == 0


async def test_malformed_context_cannot_insert_tenant_events(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a = two_orgs[0]
    ctx = tctx(a.tenant_id, a.owner_id)
    async with expect_pg("42501", "row-level security"), app_db.scoped(ctx) as s:
        await s.execute(text("SELECT set_config('app.tenant_id', 'garbage', true)"))
        await s.execute(text(INSERT_AUDIT), audit_params(a))


# ============================================================================ NULL-tenant events


def anonymous_event(**overrides: Any) -> list[Any]:
    row: dict[str, Any] = {
        "id": new_uuid7(), "tenant": None, "actor_type": "anonymous", "actor": None,
        "action": "auth.login.failed", "outcome": "failure",
        "details": json.dumps({"reason": "invalid_credentials"}),
    }  # fmt: skip
    row.update(overrides)
    return list(row.values())


async def test_null_tenant_event_insertable_without_context_and_hidden_from_tenants(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], app_conn: asyncpg.Connection,
    owner_conn: asyncpg.Connection,
) -> None:  # fmt: skip
    event_id = new_uuid7()
    await app_conn.execute(INSERT_AUDIT_RAW, *anonymous_event(id=event_id))
    for org in two_orgs:  # readable by no tenant
        null_rows = "SELECT count(*) FROM audit_log WHERE tenant_id IS NULL"
        assert await values(app_db, tctx(org.tenant_id, org.owner_id), null_rows) == [0]
    assert await app_conn.fetchval("SELECT count(*) FROM audit_log WHERE id = $1", event_id) == 0
    # It really was stored: the owner temporarily lifts FORCE inside a rolled-back transaction.
    tx = owner_conn.transaction()
    await tx.start()
    try:
        await owner_conn.execute("ALTER TABLE audit_log NO FORCE ROW LEVEL SECURITY")
        stored = await owner_conn.fetchrow(
            "SELECT tenant_id, actor_type FROM audit_log WHERE id = $1", event_id
        )
    finally:
        await tx.rollback()
    assert stored is not None
    assert (stored["tenant_id"], stored["actor_type"]) == (None, "anonymous")


async def test_tenant_scoped_transaction_cannot_write_orphan_events(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    """Tenant-scoped writes must carry the tenant: no hiding events from tenant admins."""
    a = two_orgs[0]
    async with expect_pg("42501", "row-level security"):
        await run(app_db, tctx(a.tenant_id, a.owner_id), INSERT_AUDIT,
                  **audit_params(a, tenant=None))  # fmt: skip


async def test_no_context_cannot_write_tenant_events(
    two_orgs: tuple[Org, Org], app_conn: asyncpg.Connection
) -> None:
    a = two_orgs[0]
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        await app_conn.execute(INSERT_AUDIT_RAW, *anonymous_event(tenant=a.tenant_id))


async def test_preauth_scope_is_read_only_for_audit(app_db: TenantDatabase) -> None:
    lookup = PreauthLookup.login_email("x@example.com")
    async with expect_pg("25006", "read-only"), app_db.preauth(lookup) as s:
        await s.execute(
            text("INSERT INTO audit_log (id, actor_type, action, outcome) "
                 "VALUES (:id, 'anonymous', 'auth.login.failed', 'failure')"),
            {"id": new_uuid7()},
        )  # fmt: skip


# ============================================================================ append-only


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_log SET outcome = 'success'",
        "UPDATE audit_log SET details = '{}'::jsonb",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
    ],
)
async def test_app_role_cannot_modify_or_remove_events(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], sql: str
) -> None:
    a = two_orgs[0]
    await write_event(app_db, a)
    async with expect_pg("42501", "permission denied"):
        await run(app_db, tctx(a.tenant_id, a.owner_id), sql)
    assert len(await values(app_db, tctx(a.tenant_id, a.owner_id), "SELECT id FROM audit_log")) == 1


async def test_owner_blocked_by_rls_and_by_append_only_triggers(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], owner_conn: asyncpg.Connection
) -> None:
    """Two independent layers stop even the table owner from rewriting history."""
    a = two_orgs[0]
    event_id = await write_event(app_db, a)
    # Layer 1 (RLS): FORCE applies to the owner and there is no UPDATE/DELETE policy, so even
    # with the tenant context the rows are not targetable.
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(a.tenant_id))
        assert (
            await owner_conn.fetchval("SELECT count(*) FROM audit_log WHERE id = $1", event_id) == 1
        )
        assert (
            await owner_conn.execute(
                "UPDATE audit_log SET outcome = 'success' WHERE id = $1", event_id
            )
            == "UPDATE 0"
        )
        assert await owner_conn.execute("DELETE FROM audit_log WHERE id = $1", event_id) == (
            "DELETE 0"
        )
    # Layer 2 (triggers): even with RLS switched off by the owner, UPDATE/DELETE/TRUNCATE are
    # rejected. The ALTER is rolled back with the failed transaction.
    for sql in (
        "UPDATE audit_log SET outcome = 'success' WHERE id = $1",
        "DELETE FROM audit_log WHERE id = $1",
        "TRUNCATE audit_log",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):  # noqa: PT012 - one transaction
            async with owner_conn.transaction():
                await owner_conn.execute("ALTER TABLE audit_log NO FORCE ROW LEVEL SECURITY")
                await owner_conn.execute(sql, *([event_id] if "$1" in sql else []))
    assert await owner_conn.fetchval(
        "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'public.audit_log'::regclass"
    )


async def test_created_at_is_server_assigned(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a = two_orgs[0]
    async with expect_pg("42501", "permission denied"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, action, outcome, "
            "created_at) VALUES (:id, :t, 'user', :u, 'tenant.updated', 'success', "
            "'2000-01-01')",
            id=new_uuid7(), t=a.tenant_id, u=a.owner_id,
        )  # fmt: skip
    event_id = await write_event(app_db, a)
    age = await values(
        app_db, tctx(a.tenant_id, a.owner_id),
        "SELECT extract(epoch FROM now() - created_at) FROM audit_log WHERE id = :i", i=event_id,
    )  # fmt: skip
    assert 0 <= float(age[0]) < 60


# ============================================================================ constraints


async def test_details_size_limit(app_db: TenantDatabase, two_orgs: tuple[Org, Org]) -> None:
    a = two_orgs[0]
    fits = json.dumps({"k": "x" * 8000})
    assert len(fits.encode()) <= 8192
    await write_event(app_db, a, details=fits)
    too_big = json.dumps({"k": "x" * 8200})
    async with expect_pg("23514", "ck_audit_log_details"):
        await write_event(app_db, a, details=too_big)
    async with expect_pg("23514", "ck_audit_log_details"):
        await write_event(app_db, a, details=json.dumps(["not", "an", "object"]))


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"outcome": "maybe"}, "ck_audit_log_outcome"),
        ({"action": "NoDots"}, "ck_audit_log_action"),
        ({"action": "auth.login; DROP TABLE"}, "ck_audit_log_action"),
        ({"action": "a." + "b" * 120}, "ck_audit_log_action"),
        ({"rid": "abc\ninjected log line"}, "ck_audit_log_request_id"),
        ({"rid": "x" * 129}, "ck_audit_log_request_id"),
        ({"actor_type": "root"}, "ck_audit_log_actor_(type|identity)"),
        ({"actor_type": "user", "actor": None}, "ck_audit_log_actor_identity"),
        ({"actor_type": "anonymous"}, "ck_audit_log_actor_identity"),  # anonymous with an id
    ],
)
async def test_value_constraints(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], overrides: dict[str, Any], constraint: str
) -> None:
    async with expect_pg("23514", constraint):
        await write_event(app_db, two_orgs[0], **overrides)


# ============================================================================ ADR-0013 semantics


async def test_failed_audit_write_rolls_back_the_security_change(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    """Same-transaction rule: if the audit insert fails, the security change must not persist."""
    a = two_orgs[0]
    member, _ = await create_user_in(app_db, a.tenant_id, MEMBER)  # owner changes SOMEONE ELSE
    ctx = tctx(a.tenant_id, a.owner_id)
    async with expect_pg("23514", "ck_audit_log_details"), app_db.scoped(ctx) as s:
        updated = await s.execute(
            text("UPDATE memberships SET role_id = :r WHERE user_id = :u"),
            {"r": VIEWER, "u": member},
        )
        assert updated.rowcount == 1  # type: ignore[attr-defined]  # change applied in-tx
        await s.execute(text(INSERT_AUDIT), audit_params(a, details=json.dumps({"x": "y" * 9000})))
    roles = await values(app_db, ctx, "SELECT role_id FROM memberships WHERE user_id = :u",
                         u=member)  # fmt: skip
    assert roles == [MEMBER]  # role change rolled back together with the failed audit write
    assert await values(app_db, ctx, "SELECT count(*) FROM audit_log") == [0]


async def test_rejection_event_persists_in_independent_transaction(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    """Rejected operation rolls back; its denial event (separate transaction) is kept."""
    a = two_orgs[0]
    ctx = tctx(a.tenant_id, a.owner_id)
    with pytest.raises(PermissionError):  # noqa: PT012 - one transaction
        async with app_db.scoped(ctx) as s:
            await s.execute(text("UPDATE tenants SET name = 'should not stick'"))
            raise PermissionError("authorization denied")  # the rejected operation
    await write_event(app_db, a, action="authz.denied", outcome="denied")
    assert await values(app_db, ctx, "SELECT name FROM tenants") == ["AUDIT-A"]
    assert await values(app_db, ctx, "SELECT action FROM audit_log") == ["authz.denied"]


async def test_rejection_stands_when_its_audit_write_fails(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    """A failing independent audit attempt must not turn a rejection into success."""
    a = two_orgs[0]
    ctx = tctx(a.tenant_id, a.owner_id)
    with pytest.raises(PermissionError):  # noqa: PT012 - one transaction
        async with app_db.scoped(ctx) as s:
            await s.execute(text("UPDATE tenants SET name = 'should not stick'"))
            raise PermissionError("authorization denied")
    async with expect_pg("23514"):  # the audit attempt itself fails...
        await write_event(app_db, a, action="authz.denied", outcome="nonsense")
    assert await values(app_db, ctx, "SELECT name FROM tenants") == ["AUDIT-A"]  # ...still denied


# ============================================================================ migration


async def test_downgrade_removes_and_upgrade_restores_audit_log(
    migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    cfg = alembic_config(migrated_postgres.owner_url)
    await allow_retention_downgrade(migrated_postgres)
    try:
        await _alembic(command.downgrade, cfg, "0004")
    finally:
        await allow_retention_downgrade(migrated_postgres, allow=False)
    try:
        assert await owner_conn.fetchval("SELECT to_regclass('public.audit_log')") is None
        assert (
            await owner_conn.fetchval(
                "SELECT count(*) FROM pg_proc WHERE proname = 'nexus_audit_log_append_only'"
            )
            == 0
        )
    finally:
        await _alembic(command.upgrade, cfg, "head")
    assert await owner_conn.fetchval("SELECT to_regclass('public.audit_log')::text") == "audit_log"
    assert await owner_conn.fetchval(
        "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'public.audit_log'::regclass"
    )
