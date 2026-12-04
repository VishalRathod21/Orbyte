"""M2 step 1: audit-log tenant isolation for the reconciler and ledger roles (TA-1 to TA-17).

The restrictive policies of migration 0011 bind ``nexus_recon`` and ``nexus_ledger`` to an action
allowlist, the context tenant and a real resource of that tenant (or a real platform counter with
no tenant context). ``app.tenant_id`` is a self-chosen setting; ``nexus_ctx_tenant()`` parses it
and does not authenticate it. TA-17 therefore documents that the reconciler, a trusted
cross-tenant service, *can* switch to another real tenant and write allowlisted events for that
tenant's real resources, while cross-tenant and fabricated-resource rows are refused.
"""

from __future__ import annotations

import asyncio
import dataclasses
import secrets
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
from alembic import command

from tests.integration.conftest import PostgresInfo, alembic_config, run_bootstrap
from tests.integration.gateway_support import (
    GatewayEnv,
    add_budget,
    admit,
    app_connection,
    as_role,
    audit_rows,
    corrupt_counter,
    gateway_env,
    new_id,
    owner_connection,
    platform_keys,
    set_ctx,
    settle,
    superuser,
    tenant_key,
)
from tests.integration.helpers import Org

RLS = "row-level security"


@dataclasses.dataclass(frozen=True)
class World:
    a: Org
    b: Org
    attempt_a: uuid.UUID
    attempt_b: uuid.UUID
    counter_a: str
    counter_b: str
    platform: str


@pytest.fixture
async def world(gw: GatewayEnv) -> World:
    a, b = await gw.org("ta-a"), await gw.org("ta-b")
    async with app_connection(gw.pg) as app:
        await add_budget(app, a, limit=10**9)
        await add_budget(app, b, limit=10**9)
        ra, rb = await admit(app, a), await admit(app, b)
    return World(a, b, ra["attempt_id"], rb["attempt_id"], tenant_key(ra), tenant_key(rb),
                 platform_keys(ra)[-1])  # fmt: skip


async def _audit(
    conn: asyncpg.Connection,
    *,
    ctx: uuid.UUID | None,
    tenant: uuid.UUID | None,
    action: str,
    rtype: str | None,
    rid: str | None,
    actor: str = "task",
    actor_id: uuid.UUID | None = None,
    preauth: bool = False,
) -> None:
    """Insert one audit row in its own transaction (the role is whatever ``conn`` runs as)."""
    columns = "id, tenant_id, actor_type, action, resource_type, resource_id, outcome, details"
    values = "gen_random_uuid(), $1, $2, $3, $4, $5, 'success', '{}'"
    args: list[object] = [tenant, actor, action, rtype, rid]
    if actor_id is not None:
        columns += ", actor_id"
        values += ", $6"
        args.append(actor_id)
    async with conn.transaction():
        await set_ctx(conn, ctx)
        if preauth:
            await conn.execute("SELECT set_config('app.preauth_email', 'x@example.com', true)")
        await conn.execute(f"INSERT INTO audit_log ({columns}) VALUES ({values})", *args)


async def _refused(conn: asyncpg.Connection, **kwargs: object) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError) as info:
        await _audit(conn, **kwargs)  # type: ignore[arg-type]
    assert RLS in str(info.value) or "permission denied" in str(info.value), str(info.value)


# ---------------------------------------------------------------------------- TA-1 to TA-7: recon


async def test_ta1_recon_cross_tenant_row_refused(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon:
        await _refused(
            recon,
            ctx=world.a.tenant_id,
            tenant=world.b.tenant_id,
            action="gateway.budget_denied",
            rtype="tenant",
            rid=str(world.b.tenant_id),
        )


async def test_ta2_recon_other_tenants_resource_refused(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon:
        await _refused(recon, ctx=world.a.tenant_id, tenant=world.a.tenant_id,
                       action="gateway.reconciliation_stuck", rtype="llm_attempt",
                       rid=str(world.attempt_b))  # fmt: skip


async def test_ta3_recon_unlisted_action_refused_despite_m1_policy(
    gw: GatewayEnv, world: World
) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon:
        await _refused(
            recon,
            ctx=world.a.tenant_id,
            tenant=world.a.tenant_id,
            action="auth.login.failed",
            rtype=None,
            rid=None,
        )


async def test_ta4_recon_preauth_spoofing_gains_nothing(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon:
        await _refused(recon, ctx=None, tenant=None, action="auth.login.failed", rtype=None,
                       rid=None, preauth=True)  # fmt: skip
        await _refused(recon, ctx=None, tenant=None, action="gateway.budget_denied",
                       rtype="tenant", rid=str(world.a.tenant_id), preauth=True)  # fmt: skip
        # The one allowed platform shape: a real platform counter, no tenant context.
        await _audit(recon, ctx=None, tenant=None, action="gateway.budget_invariant_unverified",
                     rtype="budget_counter", rid=world.platform, preauth=True)  # fmt: skip


async def test_ta5_recon_scope_and_resource_mismatches_refused(
    gw: GatewayEnv, world: World
) -> None:
    unverified = "gateway.budget_invariant_unverified"
    async with as_role(gw.pg, "nexus_recon") as recon:
        await _refused(
            recon,
            ctx=None,
            tenant=None,
            action=unverified,
            rtype="budget_counter",
            rid=world.counter_a,
        )  # platform row naming a tenant counter
        await _refused(
            recon,
            ctx=world.a.tenant_id,
            tenant=world.a.tenant_id,
            action=unverified,
            rtype="budget_counter",
            rid=world.platform,
        )  # tenant row, platform counter
        await _refused(
            recon,
            ctx=world.a.tenant_id,
            tenant=world.a.tenant_id,
            action=unverified,
            rtype="budget_counter",
            rid="t:does-not-exist",
        )  # fabricated
        await _refused(recon, ctx=world.a.tenant_id, tenant=world.a.tenant_id,
                       action="gateway.reconciliation_stuck", rtype="llm_attempt",
                       rid="not-a-uuid")  # malformed: refused, not a cast error  # fmt: skip
        await _refused(recon, ctx=world.a.tenant_id, tenant=world.a.tenant_id,
                       action="gateway.reconciliation_stuck", rtype="llm_attempt",
                       rid=str(new_id()))  # fabricated attempt  # fmt: skip


async def test_ta6_recon_actor_type_and_columns_limited(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon:
        await _refused(recon, ctx=world.a.tenant_id, tenant=world.a.tenant_id,
                       action="gateway.budget_denied", rtype="tenant", rid=str(world.a.tenant_id),
                       actor="system")  # fmt: skip
        for column in ("ip", "user_agent", "actor_id", "session_id", "request_id"):
            async with recon.transaction():
                await set_ctx(recon, world.a.tenant_id)
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                    await recon.execute(
                        f"INSERT INTO audit_log (id, tenant_id, actor_type, action, outcome, "
                        f"resource_type, resource_id, {column}) VALUES (gen_random_uuid(), $1, "
                        f"'task', 'gateway.budget_denied', 'success', 'tenant', $2, NULL)",
                        world.a.tenant_id, str(world.a.tenant_id))  # fmt: skip


async def test_ta7_recon_reads_only_denial_rows_of_its_context(
    gw: GatewayEnv, world: World
) -> None:
    async with app_connection(gw.pg) as app, app.transaction():  # an M1 audit row for A
        await set_ctx(app, world.a.tenant_id, world.a.owner_id)
        await app.execute(
            "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, action, outcome) "
            "VALUES (gen_random_uuid(), $1, 'user', $2, 'tenant.updated', 'success')",
            world.a.tenant_id, world.a.owner_id)  # fmt: skip
    async with as_role(gw.pg, "nexus_recon") as recon:
        for org in (world.a, world.b):
            await _audit(
                recon,
                ctx=org.tenant_id,
                tenant=org.tenant_id,
                action="gateway.budget_denied",
                rtype="tenant",
                rid=str(org.tenant_id),
            )
        async with recon.transaction():
            await set_ctx(recon, world.a.tenant_id)
            rows = await recon.fetch("SELECT tenant_id, action FROM audit_log")
        # Exactly tenant A's denial row: not A's other actions, nothing of B's.
        assert [(r["tenant_id"], r["action"]) for r in rows] == [
            (world.a.tenant_id, "gateway.budget_denied")]  # fmt: skip
        async with recon.transaction():
            await set_ctx(recon, world.a.tenant_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await recon.fetch("SELECT user_agent FROM audit_log")


# --------------------------------------------------------------------------- TA-8 to TA-12: ledger


async def test_ta8_ledger_cross_tenant_rows_refused(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_ledger") as ledger:
        await _refused(ledger, ctx=world.a.tenant_id, tenant=world.b.tenant_id, actor="system",
                       action="gateway.budget_overrun", rtype="llm_attempt",
                       rid=str(world.attempt_b))  # fmt: skip
        for action in (
            "gateway.budget_invariant_violation",
            "gateway.budget_invariant_unconfirmed",
        ):
            await _refused(
                ledger,
                ctx=world.a.tenant_id,
                tenant=world.b.tenant_id,
                actor="system",
                action=action,
                rtype="budget_counter",
                rid=world.counter_b,
            )
        await _refused(ledger, ctx=world.a.tenant_id, tenant=world.b.tenant_id, actor="operator",
                       actor_id=new_id(), action="gateway.budget_unfrozen",
                       rtype="budget_counter", rid=world.counter_b)  # fmt: skip


async def test_ta9_ledger_overrun_tenant_must_match_context(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_ledger") as ledger:
        await _refused(ledger, ctx=world.b.tenant_id, tenant=world.a.tenant_id, actor="system",
                       action="gateway.budget_overrun", rtype="llm_attempt",
                       rid=str(world.attempt_b))  # fmt: skip


async def test_ta10_ledger_counter_scope_must_match(gw: GatewayEnv, world: World) -> None:
    violation = "gateway.budget_invariant_violation"
    async with as_role(gw.pg, "nexus_ledger") as ledger:
        await _refused(
            ledger,
            ctx=None,
            tenant=None,
            actor="system",
            action=violation,
            rtype="budget_counter",
            rid=world.counter_a,
        )
        await _refused(
            ledger,
            ctx=world.a.tenant_id,
            tenant=world.a.tenant_id,
            actor="system",
            action=violation,
            rtype="budget_counter",
            rid=world.platform,
        )


async def test_ta11_ledger_actor_and_action_limited(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_ledger") as ledger:
        await _refused(ledger, ctx=world.a.tenant_id, tenant=world.a.tenant_id, actor="operator",
                       action="gateway.budget_unfrozen", rtype="budget_counter",
                       rid=world.counter_a)  # no actor_id  # fmt: skip
        await _refused(
            ledger,
            ctx=world.a.tenant_id,
            tenant=world.a.tenant_id,
            actor="system",
            action="tenant.updated",
            rtype="budget_counter",
            rid=world.counter_a,
        )
        await _refused(ledger, ctx=world.a.tenant_id, tenant=world.a.tenant_id, actor="task",
                       action="gateway.budget_overrun", rtype="llm_attempt",
                       rid=str(world.attempt_a))  # fmt: skip


async def test_ta12_freeze_refuses_foreign_counters_before_any_lock(
    gw: GatewayEnv, world: World
) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon, superuser(gw.pg) as su:
        for ctx, key in ((world.a.tenant_id, world.counter_b), (world.a.tenant_id, world.platform)):
            tr = recon.transaction()
            await tr.start()
            try:
                await set_ctx(recon, ctx)
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="tenant context"):
                    await recon.fetchval("SELECT nexus_freeze_counter($1)", key)
                async with su.transaction():
                    assert await su.fetchval("SELECT 1 FROM budget_counters WHERE counter_key = $1 "
                                             "FOR UPDATE NOWAIT", key) == 1  # fmt: skip
            finally:
                await tr.rollback()
        for action in (
            "gateway.budget_invariant_violation",
            "gateway.budget_invariant_unconfirmed",
        ):
            assert await audit_rows(su, action, world.counter_b) == []


# ------------------------------------------------------------- TA-13 to TA-15: legitimate events


async def test_ta13_legitimate_tenant_scoped_events(gw: GatewayEnv, world: World) -> None:
    a = world.a
    async with as_role(gw.pg, "nexus_recon") as recon, superuser(gw.pg) as su:
        await _audit(recon, ctx=a.tenant_id, tenant=a.tenant_id,
                     action="gateway.budget_invariant_unverified", rtype="budget_counter",
                     rid=world.counter_a)  # fmt: skip
        for action in ("gateway.budget_denied", "gateway.budget_denied_counts_lost"):
            await _audit(
                recon,
                ctx=a.tenant_id,
                tenant=a.tenant_id,
                action=action,
                rtype="tenant",
                rid=str(a.tenant_id),
            )
        await _audit(recon, ctx=a.tenant_id, tenant=a.tenant_id,
                     action="gateway.reconciliation_stuck", rtype="llm_attempt",
                     rid=str(world.attempt_a))  # fmt: skip
        async with recon.transaction():
            await set_ctx(recon, a.tenant_id)
            assert await recon.fetchval("SELECT nexus_freeze_counter($1)",
                                        world.counter_a) == "unconfirmed"  # fmt: skip
        stored = await su.fetch(
            "SELECT action, tenant_id, resource_type, resource_id FROM audit_log "
            "WHERE tenant_id = $1 AND action LIKE 'gateway.%'", a.tenant_id)  # fmt: skip
        assert {r["action"] for r in stored} >= {
            "gateway.budget_invariant_unverified", "gateway.budget_denied",
            "gateway.budget_denied_counts_lost", "gateway.reconciliation_stuck",
            "gateway.budget_invariant_unconfirmed",
        }  # fmt: skip
    # Ledger: an overrun through real settlement.
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        row = await admit(app, a, deployment="dep-small", max_tokens=10)
        await settle(app, a, row["attempt_id"], tokens=(500, 0, 0))
        [overrun] = await audit_rows(su, "gateway.budget_overrun", str(row["attempt_id"]))
        assert overrun["tenant_id"] == a.tenant_id


async def test_ta14_legitimate_platform_scoped_events(gw: GatewayEnv, world: World) -> None:
    async with as_role(gw.pg, "nexus_recon") as recon, superuser(gw.pg) as su:
        await _audit(recon, ctx=None, tenant=None, action="gateway.budget_invariant_unverified",
                     rtype="budget_counter", rid=world.platform)  # fmt: skip
        async with recon.transaction():
            await set_ctx(recon, None)
            assert await recon.fetchval("SELECT nexus_freeze_counter($1)",
                                        world.platform) == "unconfirmed"  # fmt: skip
        rows = await audit_rows(su, "gateway.budget_invariant_unconfirmed", world.platform)
        assert rows
        assert all(r["tenant_id"] is None for r in rows)


async def test_ta15_app_cannot_write_tenantless_gateway_rows(gw: GatewayEnv, world: World) -> None:
    async with app_connection(gw.pg) as app, app.transaction():
        await set_ctx(app, world.a.tenant_id, world.a.owner_id)
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match=RLS):
            await app.execute(
                "INSERT INTO audit_log (id, tenant_id, actor_type, action, resource_type, "
                "resource_id, outcome) VALUES (gen_random_uuid(), NULL, 'system', "
                "'gateway.budget_invariant_violation', 'budget_counter', $1, 'failure')",
                world.platform)  # fmt: skip


# ---------------------------------------------------- TA-17: the reconciler's trust boundary


async def test_ta17_recon_context_switch_to_real_resource_is_accepted(
    gw: GatewayEnv, world: World
) -> None:
    """EXPECTED ACCEPTANCE (documented trust boundary, ADR-0020): the reconciler switches its
    context from tenant A to tenant B and writes an allowlisted event for a real B resource. The
    context helper does not authenticate tenant identity, so this is allowed by design. The
    residual risk (misleading but structurally valid events) is accepted and documented."""
    a, b = world.a, world.b
    async with as_role(gw.pg, "nexus_recon") as recon, superuser(gw.pg) as su:
        await _audit(recon, ctx=a.tenant_id, tenant=a.tenant_id,
                     action="gateway.reconciliation_stuck", rtype="llm_attempt",
                     rid=str(world.attempt_a))  # fmt: skip
        await _audit(recon, ctx=b.tenant_id, tenant=b.tenant_id,
                     action="gateway.reconciliation_stuck", rtype="llm_attempt",
                     rid=str(world.attempt_b))  # ACCEPTED  # fmt: skip
        [row] = await audit_rows(su, "gateway.reconciliation_stuck", str(world.attempt_b))
        assert row["tenant_id"] == b.tenant_id
        assert row["actor_type"] == "task"
        # Controls: still refused under context B.
        await _refused(recon, ctx=b.tenant_id, tenant=a.tenant_id,
                       action="gateway.reconciliation_stuck", rtype="llm_attempt",
                       rid=str(world.attempt_a))  # cross-tenant row  # fmt: skip
        await _refused(recon, ctx=b.tenant_id, tenant=b.tenant_id,
                       action="gateway.reconciliation_stuck", rtype="llm_attempt",
                       rid=str(world.attempt_a))  # A's resource  # fmt: skip
        await _refused(recon, ctx=b.tenant_id, tenant=b.tenant_id,
                       action="gateway.reconciliation_stuck", rtype="llm_attempt",
                       rid=str(new_id()))  # fabricated  # fmt: skip
        await _refused(
            recon,
            ctx=b.tenant_id,
            tenant=b.tenant_id,
            action="tenant.updated",
            rtype="tenant",
            rid=str(b.tenant_id),
        )  # not allowlisted


# ----------------------------------- fresh database: TA-16, platform freeze, mutation sensitivity


async def _fresh(pg: PostgresInfo) -> PostgresInfo:
    name = f"nexus_gw_{secrets.token_hex(4)}"
    async with superuser(pg) as su:
        await su.execute(f'CREATE DATABASE "{name}" OWNER nexus_owner')
    return dataclasses.replace(pg, db=name)


@pytest.fixture
async def fresh(migrated_postgres: PostgresInfo) -> AsyncIterator[PostgresInfo]:
    info = await _fresh(migrated_postgres)
    try:
        await run_bootstrap(info)
        yield info
    finally:
        async with superuser(dataclasses.replace(info, db="postgres")) as su:
            await su.execute(f'DROP DATABASE IF EXISTS "{info.db}" WITH (FORCE)')


_POLICY_SQL = (
    "SELECT policyname, permissive, roles::text[] AS roles, cmd, qual, with_check FROM pg_policies "
    "WHERE schemaname = 'public' AND tablename = $1 ORDER BY policyname"
)


async def test_ta16_m1_policies_unchanged_and_new_policies_exact(fresh: PostgresInfo) -> None:
    cfg = alembic_config(fresh.owner_url)
    await asyncio.to_thread(command.upgrade, cfg, "0010")
    async with superuser(fresh) as su:
        before = {t: [dict(r) for r in await su.fetch(_POLICY_SQL, t)]
                  for t in ("audit_log", "tenants")}  # fmt: skip
    await asyncio.to_thread(command.upgrade, cfg, "head")
    async with superuser(fresh) as su:
        after = {t: [dict(r) for r in await su.fetch(_POLICY_SQL, t)]
                 for t in ("audit_log", "tenants")}  # fmt: skip
    # Milestone 4.1 (0028) adds exactly one tenants policy: the retention definer role reads ids.
    # Milestone 5 (0029) adds exactly one more: the dispatch definer role (recovery scan) reads ids.
    definer = {"tenants_retention": "nexus_retention", "tenants_dispatch": "nexus_dispatch"}
    added = [p for p in after["tenants"] if p["policyname"] in definer]
    assert sorted(
        (p["policyname"], p["permissive"], p["roles"], p["cmd"], p["qual"]) for p in added
    ) == [
        ("tenants_dispatch", "PERMISSIVE", ["nexus_dispatch"], "SELECT", "true"),
        ("tenants_retention", "PERMISSIVE", ["nexus_retention"], "SELECT", "true"),
    ]
    assert [p for p in after["tenants"] if p["policyname"] not in definer] == before["tenants"]
    m1_names = {p["policyname"] for p in before["audit_log"]}
    assert m1_names == {"audit_log_select", "audit_log_insert"}
    assert [p for p in after["audit_log"] if p["policyname"] in m1_names] == before["audit_log"]
    new = {p["policyname"]: (p["permissive"], sorted(p["roles"]), p["cmd"])
           for p in after["audit_log"] if p["policyname"] not in m1_names}  # fmt: skip
    assert new == {
        "audit_log_insert_gateway_roles": ("PERMISSIVE", ["nexus_ledger", "nexus_recon"], "INSERT"),
        "audit_log_insert_recon_scope": ("RESTRICTIVE", ["nexus_recon"], "INSERT"),
        "audit_log_insert_ledger_scope": ("RESTRICTIVE", ["nexus_ledger"], "INSERT"),
        "audit_log_select_recon_scope": ("RESTRICTIVE", ["nexus_recon"], "SELECT"),
        # Milestone 4.1 (0028): the retention definer role only.
        "audit_log_retention_select": ("PERMISSIVE", ["nexus_retention"], "SELECT"),
        "audit_log_retention_delete": ("PERMISSIVE", ["nexus_retention"], "DELETE"),
        "audit_log_retention_update": ("PERMISSIVE", ["nexus_retention"], "UPDATE"),
        "audit_log_retention_insert": ("PERMISSIVE", ["nexus_retention"], "INSERT"),
    }


async def test_platform_counter_freeze_and_unfreeze(fresh: PostgresInfo) -> None:
    """Isolated database: a frozen platform counter would otherwise block every other test."""
    await asyncio.to_thread(command.upgrade, alembic_config(fresh.owner_url), "head")
    async with gateway_env(fresh) as env:
        org = await env.org("plat")
        async with app_connection(fresh) as app, as_role(fresh, "nexus_recon") as recon, \
                owner_connection(fresh) as owner, superuser(fresh) as su:  # fmt: skip
            day = platform_keys(await admit(app, org))[-1]
            await corrupt_counter(su, day)
            async with recon.transaction():
                await set_ctx(recon, None)
                assert await recon.fetchval("SELECT nexus_freeze_counter($1)", day) == "frozen"
            [violation] = await audit_rows(su, "gateway.budget_invariant_violation", day)
            assert violation["tenant_id"] is None
            with pytest.raises(asyncpg.PostgresError) as info:
                await admit(app, org)
            assert info.value.sqlstate == "NXB02"
            async with owner.transaction():
                await set_ctx(owner, None)
                assert await owner.fetchval("SELECT nexus_unfreeze_counter($1, $2)", day,
                                            new_id()) == "unfrozen"  # fmt: skip
            [unfrozen] = await audit_rows(su, "gateway.budget_unfrozen", day)
            assert unfrozen["tenant_id"] is None
            assert unfrozen["actor_type"] == "operator"


async def test_mutations_make_the_isolation_tests_fail(fresh: PostgresInfo) -> None:
    """Mutation sensitivity: weaken the policies, and TA-3 / TA-1 inserts start succeeding."""
    await asyncio.to_thread(command.upgrade, alembic_config(fresh.owner_url), "head")
    async with gateway_env(fresh) as env:
        a, b = await env.org("mut-a"), await env.org("mut-b")
        async with as_role(fresh, "nexus_recon") as recon, superuser(fresh) as su:
            await _refused(recon, ctx=a.tenant_id, tenant=a.tenant_id, action="auth.login.failed",
                           rtype=None, rid=None)  # fmt: skip
            # Mutation 1: drop the restrictive policy (back to M1's permissive policy alone).
            await su.execute("DROP POLICY audit_log_insert_recon_scope ON audit_log")
            await _audit(recon, ctx=a.tenant_id, tenant=a.tenant_id, action="auth.login.failed",
                         rtype=None, rid=None)  # TA-3 would now fail  # fmt: skip
            # Mutation 2: restrict only actor and action, not tenant or resource.
            await su.execute(
                "CREATE POLICY audit_log_insert_recon_scope ON audit_log AS RESTRICTIVE FOR "
                "INSERT TO nexus_recon WITH CHECK (actor_type = 'task' AND action = "
                "'gateway.budget_denied')")  # fmt: skip
            await _audit(recon, ctx=a.tenant_id, tenant=b.tenant_id,
                         action="gateway.budget_denied", rtype="tenant",
                         rid=str(b.tenant_id))  # TA-1 would now fail  # fmt: skip
