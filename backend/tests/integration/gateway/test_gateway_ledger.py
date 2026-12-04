"""M2 step 1: PostgreSQL-authoritative admission and settlement (migration 0011, ADR-0020 B1).

Functional behaviour of the ledger triggers. Concurrency, lock-order and mutation suites are
step 4; privilege and trigger-abuse cases are in test_gateway_db_security.py.
"""

from __future__ import annotations

import datetime as dt
import hashlib

import asyncpg
import pytest

from tests.integration.gateway_support import (
    CATALOG,
    DEP_A_RESERVED_100,
    PLATFORM,
    GatewayEnv,
    activate,
    add_budget,
    admit,
    app_connection,
    as_role,
    audit_rows,
    corrupt_counter,
    counter,
    expire_attempt,
    new_id,
    owner_connection,
    platform_keys,
    set_ctx,
    settle,
    superuser,
    tenant_key,
)


def _today() -> tuple[str, str]:
    now = dt.datetime.now(dt.UTC)
    return f"p:d:{now:%Y-%m-%d}", f"p:m:{now:%Y-%m}"


# ------------------------------------------------------------------------------------ admission


async def test_admission_reserves_on_every_derived_counter(gw: GatewayEnv) -> None:
    org = await gw.org("gw-admit")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        day, month = _today()
        before = {
            k: await su.fetchval(
                "SELECT coalesce(max(total_units), 0) FROM budget_counters WHERE counter_key = $1",
                k,
            )
            for k in (day, month)
        }
        row = await admit(app, org)
        assert row["reserved_units"] == DEP_A_RESERVED_100
        assert row["max_tokens_effective"] == 100
        assert row["catalog_version"] == CATALOG
        # Canonical order: platform month (rank 3) before platform day (rank 4).
        assert list(row["counter_keys"]) == [month, day]
        for key in (day, month):
            assert (await counter(su, key))["total_units"] >= before[key] + DEP_A_RESERVED_100
        due = await su.fetchrow("SELECT * FROM llm_attempt_due WHERE attempt_id = $1",
                                row["attempt_id"])  # fmt: skip
        assert due["due_at"] == row["expires_at"]
        assert due["resolved_at"] is None
        assert row["expires_at"] - row["created_at"] == dt.timedelta(seconds=70)


async def test_stream_expiry_and_max_tokens_cap(gw: GatewayEnv) -> None:
    org = await gw.org("gw-cap")
    async with app_connection(gw.pg) as app:
        row = await admit(app, org, max_tokens=5000, stream=True)
    assert row["max_tokens_effective"] == 100  # capped at the deployment's max_output_tokens
    assert row["reserved_units"] == DEP_A_RESERVED_100
    assert row["expires_at"] - row["created_at"] == dt.timedelta(seconds=310)


async def test_api_key_principal_derives_key_and_tenant_budgets_in_order(gw: GatewayEnv) -> None:
    org = await gw.org("gw-keys")
    async with app_connection(gw.pg) as app:
        tenant_budget = await add_budget(app, org, limit=10**9)
        key_budget = await add_budget(app, org, limit=10**8, period="day", api_key=True)
        row = await admit(app, org, as_key=True)
        user_row = await admit(app, org)
    keys = list(row["counter_keys"])
    assert keys[0].startswith(f"k:{org.tenant_id}:{org.api_key_id}:{key_budget}:d:")
    assert keys[1].startswith(f"t:{org.tenant_id}:{tenant_budget}:m:")
    assert [k[:4] for k in keys[2:]] == ["p:m:", "p:d:"]
    # A user principal never derives the API-key budget.
    assert not any(k.startswith("k:") for k in user_row["counter_keys"])


async def test_budget_exceeded_denies_without_partial_reservation(gw: GatewayEnv) -> None:
    org = await gw.org("gw-deny")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        await add_budget(app, org, limit=2 * DEP_A_RESERVED_100 - 1)
        first = await admit(app, org)
        key = tenant_key(first)
        totals = {k: (await counter(su, k))["total_units"] for k in first["counter_keys"]}
        with pytest.raises(asyncpg.PostgresError) as info:
            await admit(app, org)
        assert info.value.sqlstate == "NXB01"
        assert info.value.detail == "scope=tenant period=month"  # no amounts (S-23)
        # Nothing was reserved anywhere by the denied attempt.
        assert {k: (await counter(su, k))["total_units"] for k in first["counter_keys"]} == totals
        assert (await counter(su, key))["total_units"] == DEP_A_RESERVED_100


async def test_deployment_must_be_in_the_active_catalog(gw: GatewayEnv) -> None:
    org = await gw.org("gw-dep")
    async with app_connection(gw.pg) as app:
        with pytest.raises(asyncpg.PostgresError) as info:
            await admit(app, org, deployment="not-in-catalog")
    assert info.value.sqlstate == "NXG02"


# ----------------------------------------------------------------------------------- settlement


async def test_provider_reported_settlement_prices_with_the_intents_catalog(gw: GatewayEnv) -> None:
    org = await gw.org("gw-settle")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        await add_budget(app, org, limit=10**9)
        row = await admit(app, org)
        key = tenant_key(row)
        outcome = await settle(app, org, row["attempt_id"], tokens=(10, 5, 20))
        # (10*1000 + 5*100 + 20*4000) pUSD = 90,500 pUSD -> 91 nUSD (rounded up once).
        assert outcome["cost_units"] == 91
        assert (await counter(su, key))["total_units"] == 91
        due = await su.fetchrow("SELECT resolved_at FROM llm_attempt_due WHERE attempt_id = $1",
                                row["attempt_id"])  # fmt: skip
        assert due["resolved_at"] == outcome["recorded_at"]


async def test_exact_conversion_has_no_rounding(gw: GatewayEnv) -> None:
    org = await gw.org("gw-exact")
    async with app_connection(gw.pg) as app:
        row = await admit(app, org)
        outcome = await settle(app, org, row["attempt_id"], tokens=(1234, 0, 0))
    assert outcome["cost_units"] == 1234  # 1,234,000 pUSD = 1,234 nUSD exactly


async def test_reserved_maximum_charges_the_reservation_with_unknown_tokens(
    gw: GatewayEnv,
) -> None:
    org = await gw.org("gw-resmax")
    async with app_connection(gw.pg) as app:
        row = await admit(app, org)
        outcome = await settle(app, org, row["attempt_id"], usage_source="reserved_maximum",
                               tokens=(None, None, None), status="disconnected")  # fmt: skip
        assert outcome["cost_units"] == DEP_A_RESERVED_100
        assert [outcome[c] for c in ("input_tokens", "cached_input_tokens", "output_tokens")] == [
            None, None, None]  # fmt: skip
        # Partial counts can't be stored (and so can't price) a reserved_maximum outcome.
        other = await admit(app, org)
        with pytest.raises(asyncpg.CheckViolationError):
            await settle(app, org, other["attempt_id"], usage_source="reserved_maximum",
                         tokens=(10, None, None))  # fmt: skip


async def test_not_sent_and_provider_rejected_settle_at_zero(gw: GatewayEnv) -> None:
    org = await gw.org("gw-zero")
    async with app_connection(gw.pg) as app:
        for source in ("not_sent", "provider_rejected"):
            row = await admit(app, org)
            outcome = await settle(app, org, row["attempt_id"], usage_source=source,
                                   tokens=(0, 0, 0), status="failed")  # fmt: skip
            assert outcome["cost_units"] == 0
        row = await admit(app, org)
        with pytest.raises(asyncpg.CheckViolationError):  # zero requires zero tokens
            await settle(app, org, row["attempt_id"], usage_source="not_sent", tokens=(1, 0, 0))


async def test_overrun_is_recorded_honestly_and_audited(gw: GatewayEnv) -> None:
    org = await gw.org("gw-overrun")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        await add_budget(app, org, limit=150)
        # dep-small: cw 100, max_out 10 -> reserved max(100*1000, 90*1000 + 10*1000) = 100 nUSD.
        row = await admit(app, org, deployment="dep-small", max_tokens=10)
        assert row["reserved_units"] == 100
        key = tenant_key(row)
        outcome = await settle(app, org, row["attempt_id"], tokens=(1000, 0, 0))
        assert outcome["cost_units"] == 1000  # never clamped to the reservation
        assert (await counter(su, key))["total_units"] == 1000  # above the 150 limit: detection
        [audit] = await audit_rows(su, "gateway.budget_overrun", str(row["attempt_id"]))
        assert audit["tenant_id"] == org.tenant_id
        assert audit["actor_type"] == "system"
        assert audit["details"] is not None
        # Further admissions against the overrun counter are refused.
        with pytest.raises(asyncpg.PostgresError) as info:
            await admit(app, org, deployment="dep-small", max_tokens=10)
        assert info.value.sqlstate == "NXB01"


# --------------------------------------------------------------------------- budgets and limits


async def test_budget_validation_is_tighten_only(gw: GatewayEnv) -> None:
    org = await gw.org("gw-tighten")
    async with app_connection(gw.pg) as app:
        with pytest.raises(asyncpg.CheckViolationError, match="platform ceiling"):
            await add_budget(app, org, limit=10**15 + 1, period="day")
        await add_budget(app, org, limit=1000, period="day")
        with pytest.raises(asyncpg.CheckViolationError, match="tenant budget"):
            await add_budget(app, org, limit=1001, period="day", api_key=True)
        await add_budget(app, org, limit=1000, period="day", api_key=True)


async def test_budget_change_updates_the_current_window_counter(gw: GatewayEnv) -> None:
    org = await gw.org("gw-sync")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        budget = await add_budget(app, org, limit=10**6)
        key = tenant_key(await admit(app, org))
        assert (await counter(su, key))["limit_units"] == 10**6
        async with app.transaction():
            await set_ctx(app, org.tenant_id, org.owner_id)
            await app.execute("UPDATE budgets SET limit_units = 5000 WHERE id = $1", budget)
        assert (await counter(su, key))["limit_units"] == 5000
        async with app.transaction():
            await set_ctx(app, org.tenant_id, org.owner_id)
            await app.execute("UPDATE budgets SET enabled = false WHERE id = $1", budget)
        assert (await counter(su, key))["limit_units"] is None
        assert not any(k.startswith("t:") for k in (await admit(app, org))["counter_keys"])


async def test_platform_activation_updates_current_platform_limits(gw: GatewayEnv) -> None:
    org = await gw.org("gw-platform")
    async with app_connection(gw.pg) as app, owner_connection(gw.pg) as owner, \
            superuser(gw.pg) as su:  # fmt: skip
        day, month = platform_keys(await admit(app, org))[::-1]
        await owner.execute(
            "INSERT INTO platform_budget_versions (version_id, daily_limit_units, "
            "monthly_limit_units) VALUES ('test-platform-2', $1, $2) ON CONFLICT DO NOTHING",
            10**15 + 7, 10**16 + 7,
        )  # fmt: skip
        try:
            await activate(owner, platform="test-platform-2")
            assert (await counter(su, day))["limit_units"] == 10**15 + 7
            assert (await counter(su, month))["limit_units"] == 10**16 + 7
        finally:
            await activate(owner, platform=PLATFORM)
        assert (await counter(su, day))["limit_units"] == 10**15


async def test_catalog_activation_switches_the_version_recorded_on_intents(gw: GatewayEnv) -> None:
    org = await gw.org("gw-catalog")
    async with app_connection(gw.pg) as app, owner_connection(gw.pg) as owner:
        async with owner.transaction():
            await owner.execute(
                "INSERT INTO catalog_versions (version_id, checksum) VALUES ('test-catalog-2', $1) "
                "ON CONFLICT DO NOTHING", hashlib.sha256(b"test-catalog-2").digest())  # fmt: skip
            await owner.execute(
                "INSERT INTO catalog_deployments (version_id, deployment_id, alias, priority, "
                "provider, model, context_window, max_output_tokens, price_in_pusd, "
                "price_cached_in_pusd, price_out_pusd) VALUES ('test-catalog-2', 'dep-a', "
                "'chat-test', 0, 'fake', 'dep-a', 1000, 100, 2000, 100, 4000) "
                "ON CONFLICT DO NOTHING")  # fmt: skip
        old = await admit(app, org)
        try:
            await activate(owner, catalog="test-catalog-2")
            new = await admit(app, org)
        finally:
            await activate(owner, catalog=CATALOG)
        assert old["catalog_version"] == CATALOG
        assert new["catalog_version"] == "test-catalog-2"
        # max(1000*2000, 900*2000 + 100*4000) = 2,200,000 pUSD = 2,200 nUSD at the new prices.
        assert new["reserved_units"] == 2200
        # Settling the old intent after the switch still uses its own version's prices.
        outcome = await settle(app, org, old["attempt_id"], tokens=(1000, 0, 0))
        assert outcome["cost_units"] == 1000


# ------------------------------------------------------------------------------- expiry, freeze


async def test_expiry_and_r3_time_rules(gw: GatewayEnv) -> None:
    org = await gw.org("gw-expiry")
    async with app_connection(gw.pg) as app, as_role(gw.pg, "nexus_recon") as recon, \
            superuser(gw.pg) as su:  # fmt: skip
        live = await admit(app, org)

        async def record_expiry() -> None:
            async with recon.transaction():
                await set_ctx(recon, org.tenant_id)
                await recon.execute(
                    "INSERT INTO llm_attempt_outcomes (attempt_id, tenant_id, kind, status, "
                    "usage_source) VALUES ($1, $2, 'expired_unresolved', 'expired', "
                    "'reserved_maximum')", live["attempt_id"], org.tenant_id)  # fmt: skip

        # The reconciler can't pre-empt a live attempt.
        with pytest.raises(asyncpg.PostgresError) as info:
            await record_expiry()
        assert info.value.sqlstate == "NXG11"
        await expire_attempt(su, live["attempt_id"])
        # A late provider result can't replace the recovery decision.
        with pytest.raises(asyncpg.PostgresError) as info:
            await settle(app, org, live["attempt_id"])
        assert info.value.sqlstate == "NXG10"
        await record_expiry()
        outcome = await su.fetchrow("SELECT * FROM llm_attempt_outcomes WHERE attempt_id = $1",
                                    live["attempt_id"])  # fmt: skip
        assert outcome["cost_units"] == live["reserved_units"]
        assert await su.fetchval("SELECT resolved_at FROM llm_attempt_due WHERE attempt_id = $1",
                                 live["attempt_id"]) is not None  # fmt: skip


async def test_duplicate_outcome_adjusts_counters_once(gw: GatewayEnv) -> None:
    org = await gw.org("gw-dup")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        await add_budget(app, org, limit=10**9)
        row = await admit(app, org)
        await settle(app, org, row["attempt_id"], tokens=(100, 0, 0))
        key = tenant_key(row)
        total = (await counter(su, key))["total_units"]
        with pytest.raises(asyncpg.UniqueViolationError):
            await settle(app, org, row["attempt_id"], tokens=(1, 0, 0))
        assert (await counter(su, key))["total_units"] == total == 100


async def test_freeze_revalidates_under_lock_then_unfreeze(gw: GatewayEnv) -> None:
    org = await gw.org("gw-freeze")
    async with app_connection(gw.pg) as app, as_role(gw.pg, "nexus_recon") as recon, \
            owner_connection(gw.pg) as owner, superuser(gw.pg) as su:  # fmt: skip
        await add_budget(app, org, limit=10**9)
        row = await admit(app, org)
        key = tenant_key(row)
        async with recon.transaction():  # consistent counter: no freeze
            await set_ctx(recon, org.tenant_id)
            assert await recon.fetchval("SELECT nexus_freeze_counter($1)", key) == "unconfirmed"
        assert len(await audit_rows(su, "gateway.budget_invariant_unconfirmed", key)) == 1
        await corrupt_counter(su, key)
        async with recon.transaction():
            await set_ctx(recon, org.tenant_id)
            assert await recon.fetchval("SELECT nexus_freeze_counter($1)", key) == "frozen"
        assert (await counter(su, key))["frozen"] is True
        [violation] = await audit_rows(su, "gateway.budget_invariant_violation", key)
        assert violation["tenant_id"] == org.tenant_id
        with pytest.raises(asyncpg.PostgresError) as info:
            await admit(app, org)
        assert info.value.sqlstate == "NXB02"
        operator = new_id()
        async with owner.transaction():
            await set_ctx(owner, org.tenant_id)
            assert await owner.fetchval("SELECT nexus_unfreeze_counter($1, $2)", key,
                                        operator) == "unfrozen"  # fmt: skip
        [unfrozen] = await audit_rows(su, "gateway.budget_unfrozen", key)
        assert unfrozen["actor_type"] == "operator"
        assert unfrozen["actor_id"] == operator
        assert (await counter(su, key))["frozen"] is False
