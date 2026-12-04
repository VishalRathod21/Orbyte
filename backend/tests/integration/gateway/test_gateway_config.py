"""M2 step 2: catalog and platform-budget loading and activation; operator unfreeze.

Acceptance (approved step 2 gate): immutability, activation, rollback and refusal for runtime roles,
B-10 (catalog activation while intents are in flight), B-11 (platform activation concurrent with
intents), S-17 and S-20 through the operator path. Everything runs against the real migration 0011
schema; the operator functions use ``nexus.core.migration_db`` exactly as the CLI does.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from nexus import cli
from nexus.core.migration_db import migration_connection
from nexus.modules.gateway import config_store
from nexus.modules.gateway.catalog import Catalog, parse_catalog
from nexus.modules.gateway.platform_budget import PlatformBudget
from nexus.modules.identity.operator import operator_actor_id
from tests.integration.gateway_support import (
    GatewayEnv,
    add_budget,
    admit,
    app_connection,
    as_role,
    audit_rows,
    corrupt_counter,
    counter,
    owner_connection,
    platform_keys,
    set_ctx,
    settle,
    superuser,
    tenant_key,
)

IN_FLIGHT = 50  # B-10: 50 intents in flight during activation
EXAMPLE_CATALOG = (
    Path(__file__).resolve().parents[4] / "deploy" / "catalog" / "catalog.example.toml"
)
DEP: dict[str, Any] = {
    # Same shape as the Step 1 test deployment dep-a, served by a supported provider.
    "deployment_id": "dep-a", "alias": "chat-test", "priority": 0, "provider": "openai",
    "model": "model-a", "context_window": 1000, "max_output_tokens": 100,
    "price_in_pusd": 1000, "price_cached_in_pusd": 100, "price_out_pusd": 4000,
}  # fmt: skip


def _vid(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def _catalog(version_id: str, *, price_mult: int = 1) -> Catalog:
    dep = {**DEP, **{k: DEP[k] * price_mult for k in DEP if k.startswith("price_")}}
    small = {**dep, "deployment_id": "dep-small", "alias": "chat-small", "context_window": 100,
             "max_output_tokens": 10}  # fmt: skip
    return parse_catalog({"version_id": version_id, "deployments": [dep, small]})


async def _load(gw: GatewayEnv, item: Catalog | PlatformBudget) -> config_store.LoadResult:
    async with migration_connection(url=gw.pg.owner_url) as conn:
        if isinstance(item, Catalog):
            return await config_store.load_catalog(conn, item)
        return await config_store.load_platform_budget(conn, item)


async def _activate(gw: GatewayEnv, kind: str, version: str) -> config_store.ActivationResult:
    async with migration_connection(url=gw.pg.owner_url) as conn:
        if kind == "catalog":
            return await config_store.activate_catalog(conn, version)
        return await config_store.activate_platform_budget(conn, version)


async def _active(su: asyncpg.Connection, table: str) -> asyncpg.Record:
    row = await su.fetchrow(f"SELECT * FROM {table} WHERE id = 1")
    assert row is not None
    return row


async def _audit_count(su: asyncpg.Connection) -> int:
    return int(await su.fetchval("SELECT count(*) FROM audit_log"))


# ------------------------------------------------------------------- loading and immutability


async def test_load_creates_an_inactive_immutable_version(gw: GatewayEnv) -> None:
    catalog = _catalog(_vid("cat"))
    async with superuser(gw.pg) as su:
        audits, active = await _audit_count(su), await _active(su, "catalog_active")
        assert await _load(gw, catalog) == config_store.LoadResult(catalog.version_id, True)
        version = await su.fetchrow(
            "SELECT * FROM catalog_versions WHERE version_id = $1", catalog.version_id
        )
        assert version is not None
        assert bytes(version["checksum"]) == catalog.checksum()
        assert version["loaded_by"] == "nexus_owner"
        rows = await su.fetch(
            "SELECT deployment_id, price_in_pusd, price_out_pusd FROM catalog_deployments "
            "WHERE version_id = $1 ORDER BY deployment_id",
            catalog.version_id,
        )
        assert [tuple(r) for r in rows] == [("dep-a", 1000, 4000), ("dep-small", 1000, 4000)]
        assert await _active(su, "catalog_active") == active  # loading never activates
        # Same content again: a no-op. Different content under the same id: refused.
        assert await _load(gw, catalog) == config_store.LoadResult(catalog.version_id, False)
        with pytest.raises(config_store.OperatorConfigError, match="different content"):
            await _load(gw, _catalog(catalog.version_id, price_mult=2))
        # Versions are immutable for the migration role too (RLS hides them from UPDATE/DELETE,
        # and the append-only trigger refuses even a superuser).
        async with owner_connection(gw.pg) as owner:
            assert await owner.execute(
                "UPDATE catalog_deployments SET price_in_pusd = 1 WHERE version_id = $1",
                catalog.version_id,
            ) == "UPDATE 0"  # fmt: skip
        with pytest.raises(asyncpg.PostgresError, match="append-only"):
            await su.execute(
                "UPDATE catalog_deployments SET price_in_pusd = 1 WHERE version_id = $1",
                catalog.version_id,
            )
        assert await _audit_count(su) == audits  # approved contract: no audit rows for loading


async def test_platform_budget_load_is_idempotent_and_immutable(gw: GatewayEnv) -> None:
    budget = PlatformBudget(_vid("plat"), 10**12, 10**13)
    assert (await _load(gw, budget)).created
    assert not (await _load(gw, budget)).created
    with pytest.raises(config_store.OperatorConfigError, match="different limits"):
        await _load(gw, PlatformBudget(budget.version_id, 10**12, 10**14))
    async with superuser(gw.pg) as su:
        row = await su.fetchrow(
            "SELECT * FROM platform_budget_versions WHERE version_id = $1", budget.version_id
        )
        assert row is not None
        assert (row["daily_limit_units"], row["monthly_limit_units"], row["loaded_by"]) == (
            10**12, 10**13, "nexus_owner")  # fmt: skip


async def test_example_versions_are_refused_by_load(gw: GatewayEnv) -> None:
    with pytest.raises(config_store.OperatorConfigError, match="example version id"):
        await _load(gw, _catalog("example-1"))
    with pytest.raises(config_store.OperatorConfigError, match="example version id"):
        await _load(gw, PlatformBudget("example-1", 1, 2))


# ------------------------------------------------------------------------ activation, rollback


async def test_activation_switch_rollback_and_integrity(gw: GatewayEnv) -> None:
    v1, v2 = _catalog(_vid("cat")), _catalog(_vid("cat"), price_mult=2)
    for c in (v1, v2):
        await _load(gw, c)
    async with superuser(gw.pg) as su:
        audits = await _audit_count(su)
        first = await _activate(gw, "catalog", v1.version_id)
        assert first.changed
        assert first.previous_version_id == "test-catalog-1"
        assert (await _activate(gw, "catalog", v2.version_id)).previous_version_id == v1.version_id
        rollback = await _activate(gw, "catalog", v1.version_id)  # rollback = activate an old one
        assert (rollback.previous_version_id, rollback.version_id) == (v2.version_id, v1.version_id)
        active = await _active(su, "catalog_active")
        assert (active["version_id"], active["activated_by"]) == (v1.version_id, "nexus_owner")
        assert not (await _activate(gw, "catalog", v1.version_id)).changed
        assert (await _active(su, "catalog_active"))["activated_at"] == active["activated_at"]
        assert await _audit_count(su) == audits  # approved contract: no audit rows
        # Unknown, unverifiable and tampered versions are never activated.
        for bad, why in (("no-such-version", "does not exist"),
                         ("test-catalog-1", "does not match its recorded checksum")):  # fmt: skip
            with pytest.raises(config_store.OperatorConfigError, match=why):
                await _activate(gw, "catalog", bad)
        async with owner_connection(gw.pg) as owner:  # owner may append, not change, rows
            await owner.execute(
                "INSERT INTO catalog_deployments (version_id, deployment_id, alias, priority, "
                "provider, model, context_window, max_output_tokens, price_in_pusd, "
                "price_cached_in_pusd, price_out_pusd) "
                "VALUES ($1, 'sneaky', 'chat-test', 5, 'openai', 'm', 1000, 10, 1, 0, 1)",
                v2.version_id,
            )
        with pytest.raises(config_store.OperatorConfigError, match="recorded checksum"):
            await _activate(gw, "catalog", v2.version_id)
        assert (await _active(su, "catalog_active"))["version_id"] == v1.version_id


async def test_runtime_and_superuser_connections_are_refused(gw: GatewayEnv) -> None:
    """S-17 through the operator path: only the migration role may load or activate."""
    catalog = _catalog(_vid("cat"))
    for url in (gw.pg.app_url, gw.pg.url("postgres", gw.pg.superuser_password)):
        async with migration_connection(url=url) as conn:
            with pytest.raises(config_store.OperatorConfigError, match="migration credentials"):
                await config_store.load_catalog(conn, catalog)
            with pytest.raises(config_store.OperatorConfigError, match="migration credentials"):
                await config_store.activate_catalog(conn, "test-catalog-1")
            with pytest.raises(config_store.OperatorConfigError, match="migration credentials"):
                await config_store.activate_platform_budget(conn, "test-platform-1")
    async with app_connection(gw.pg) as app:  # and the database refuses it on its own
        for sql in (
            "INSERT INTO catalog_versions (version_id, checksum) VALUES ('x', '\\x00')",
            "UPDATE catalog_active SET version_id = 'test-catalog-1'",
            "UPDATE platform_budget_active SET version_id = 'test-platform-1'",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app.execute(sql)
    async with as_role(gw.pg, "nexus_recon") as recon:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await recon.execute("UPDATE catalog_active SET version_id = 'test-catalog-1'")


# ------------------------------------------------------------- B-10: activation with intents


async def test_b10_committed_intents_keep_their_version_and_settlement(gw: GatewayEnv) -> None:
    org = await gw.org("cfg-b10a")
    old, new = _catalog(_vid("cat")), _catalog(_vid("cat"), price_mult=2)
    for c in (old, new):
        await _load(gw, c)
    await _activate(gw, "catalog", old.version_id)
    async with app_connection(gw.pg) as app:
        intents = [await admit(app, org) for _ in range(IN_FLIGHT)]
        assert {(i["catalog_version"], i["reserved_units"]) for i in intents} == {
            (old.version_id, 1300)}  # fmt: skip
        await _activate(gw, "catalog", new.version_id)
        after = await admit(app, org)
        assert (after["catalog_version"], after["reserved_units"]) == (new.version_id, 2600)
        # Settlement prices each intent with its own recorded version: 10 in + 10 out tokens.
        # Old prices: (10*1000 + 10*4000 + 999) // 1000 = 50; new prices would give 100.
        outcomes = [await settle(app, org, i["attempt_id"]) for i in intents]
        assert {o["cost_units"] for o in outcomes} == {50}
        assert (await settle(app, org, after["attempt_id"]))["cost_units"] == 100
        # Rollback re-activates the old version for new intents only.
        await _activate(gw, "catalog", old.version_id)
        assert (await admit(app, org))["catalog_version"] == old.version_id


async def _open_intent(conn: asyncpg.Connection, org: Any) -> tuple[Any, asyncpg.Record]:
    """Start an admission transaction and leave it uncommitted (it holds F shared)."""
    tx = conn.transaction()
    await tx.start()
    await set_ctx(conn, org.tenant_id, org.owner_id)
    row = await conn.fetchrow(
        "INSERT INTO llm_attempts (attempt_id, tenant_id, request_id, attempt_no, actor_type, "
        "user_id, deployment_id, max_tokens_requested, stream) "
        "VALUES ($1, $2, $3, 1, 'user', $4, 'dep-a', 100, false) "
        "RETURNING attempt_id, catalog_version, platform_budget_version",
        uuid.uuid4(), org.tenant_id, f"req-{secrets.token_hex(6)}", org.owner_id,
    )  # fmt: skip
    assert row is not None
    return tx, row


async def _connections(gw: GatewayEnv, n: int) -> list[asyncpg.Connection]:
    return [await asyncpg.connect(gw.pg.dsn("nexus_app", gw.pg.app_password)) for _ in range(n)]


async def test_b10_activation_waits_for_an_open_admission(gw: GatewayEnv) -> None:
    """F exclusive: activation waits for an uncommitted admission (F shared); admissions that
    arrive while it waits queue behind it and see only the new version."""
    org = await gw.org("cfg-b10b")
    old, new = _catalog(_vid("cat")), _catalog(_vid("cat"), price_mult=3)
    for c in (old, new):
        await _load(gw, c)
    await _activate(gw, "catalog", old.version_id)
    conns = await _connections(gw, 11)
    try:
        tx, open_row = await _open_intent(conns[0], org)
        activation = asyncio.create_task(_activate(gw, "catalog", new.version_id))
        await asyncio.sleep(0.5)
        assert not activation.done()  # blocked behind the open admission
        late = [asyncio.create_task(admit(c, org)) for c in conns[1:]]
        await asyncio.sleep(0.3)
        assert not any(t.done() for t in late)  # queued behind the waiting activation
        await tx.commit()
        result = await asyncio.wait_for(activation, timeout=10)
        assert result.previous_version_id == old.version_id
        late_rows = await asyncio.gather(*late)
        assert open_row["catalog_version"] == old.version_id
        assert {row["catalog_version"] for row in late_rows} == {new.version_id}
        assert {row["reserved_units"] for row in late_rows} == {3900}
    finally:
        for c in conns:
            await c.close()


async def test_b10_concurrent_admissions_each_see_one_version(gw: GatewayEnv) -> None:
    """50 concurrent admissions race one activation. Each intent records exactly one version, and
    the switch is atomic: every old-version intent was created before the activation took effect
    and every new-version intent after it."""
    org = await gw.org("cfg-b10c")
    old, new = _catalog(_vid("cat")), _catalog(_vid("cat"), price_mult=2)
    for c in (old, new):
        await _load(gw, c)
    await _activate(gw, "catalog", old.version_id)
    conns = await _connections(gw, IN_FLIGHT)
    try:
        tasks = [asyncio.create_task(admit(c, org)) for c in conns]
        async with superuser(gw.pg) as su:
            for _ in range(1000):  # until a few old-version intents have committed
                count = await su.fetchval(
                    "SELECT count(*) FROM llm_attempts WHERE tenant_id = $1", org.tenant_id
                )
                if count >= 5:
                    break
                await asyncio.sleep(0.01)
            await _activate(gw, "catalog", new.version_id)
            rows = await asyncio.gather(*tasks)
            activated_at = (await _active(su, "catalog_active"))["activated_at"]
        by_version: dict[str, list[asyncpg.Record]] = {}
        for row in rows:
            by_version.setdefault(row["catalog_version"], []).append(row)
        assert set(by_version) <= {old.version_id, new.version_id}
        assert len(by_version[old.version_id]) >= 5
        assert all(r["created_at"] < activated_at for r in by_version[old.version_id])
        assert all(r["created_at"] > activated_at for r in by_version.get(new.version_id, []))
        expected = {old.version_id: 1300, new.version_id: 2600}
        assert all(r["reserved_units"] == expected[v] for v, rs in by_version.items() for r in rs)
    finally:
        for c in conns:
            await c.close()


async def test_activation_times_out_and_changes_nothing(
    gw: GatewayEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6 with a short timeout for the test: a stuck admission makes activation fail cleanly."""
    monkeypatch.setattr(config_store, "ACTIVATION_LOCK_TIMEOUT", "300ms")
    org = await gw.org("cfg-timeout")
    target = _catalog(_vid("cat"))
    await _load(gw, target)
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        before = await _active(su, "catalog_active")
        tx, _row = await _open_intent(app, org)
        try:
            with pytest.raises(config_store.OperatorConfigError, match="timed out"):
                await _activate(gw, "catalog", target.version_id)
            with pytest.raises(config_store.OperatorConfigError, match="timed out"):
                await _activate(gw, "platform", "test-platform-1")
        finally:
            await tx.rollback()
        assert await _active(su, "catalog_active") == before


# --------------------------------------------------------- B-11: platform budget activation


async def test_b11_platform_activation_is_atomic_with_admissions(gw: GatewayEnv) -> None:
    org = await gw.org("cfg-b11")
    async with app_connection(gw.pg) as app, app_connection(gw.pg) as holder, \
            superuser(gw.pg) as su:  # fmt: skip
        keys = platform_keys(await admit(app, org))
        day = next(k for k in keys if k.startswith("p:d:"))
        month = next(k for k in keys if k.startswith("p:m:"))
        tx, open_row = await _open_intent(holder, org)
        # Once the open intent commits, the day total is this; leave room for exactly one more.
        committed_total = (await counter(su, day))["total_units"] + 1300
        tight = PlatformBudget(_vid("plat"), committed_total + 1300, 10**16)
        await _load(gw, tight)
        activation = asyncio.create_task(_activate(gw, "platform", tight.version_id))
        await asyncio.sleep(0.5)
        assert not activation.done()  # waits for the open admission (F shared)
        queued = asyncio.create_task(admit(app, org))
        await asyncio.sleep(0.3)
        assert not queued.done()  # no admission runs against a half-applied limit
        assert (await counter(su, day))["limit_units"] == 10**15
        await tx.commit()
        result = await asyncio.wait_for(activation, timeout=10)
        assert result.previous_version_id == "test-platform-1"
        assert open_row["platform_budget_version"] == "test-platform-1"
        fits = await asyncio.wait_for(queued, timeout=10)
        assert await su.fetchval(
            "SELECT platform_budget_version FROM llm_attempts WHERE attempt_id = $1",
            fits["attempt_id"],
        ) == tight.version_id  # fmt: skip
        # Both limits switched in the activation transaction.
        assert (await counter(su, day))["limit_units"] == tight.daily_limit_units
        assert (await counter(su, month))["limit_units"] == tight.monthly_limit_units
        with pytest.raises(asyncpg.PostgresError) as info:
            await admit(app, org)
        assert info.value.sqlstate == "NXB01"  # the new ceiling applies at once
        # Rollback: the previous version restores the previous limits.
        await _activate(gw, "platform", "test-platform-1")
        assert (await counter(su, day))["limit_units"] == 10**15
        await admit(app, org)


# --------------------------------------------------------------------- unfreeze (D6, S-20)


async def test_operator_unfreeze_through_the_store(gw: GatewayEnv) -> None:
    org = await gw.org("cfg-unfreeze")
    operator = operator_actor_id("ops-test")
    async with app_connection(gw.pg) as app, as_role(gw.pg, "nexus_recon") as recon, \
            superuser(gw.pg) as su:  # fmt: skip
        await add_budget(app, org, limit=10**9)
        row = await admit(app, org)
        key = tenant_key(row)
        day = next(k for k in platform_keys(row) if k.startswith("p:d:"))
        await corrupt_counter(su, key)
        async with recon.transaction():
            await set_ctx(recon, org.tenant_id)
            assert await recon.fetchval("SELECT nexus_freeze_counter($1)", key) == "frozen"

        async def unfreeze(k: str, tenant: uuid.UUID | None, url: str | None = None) -> str:
            async with migration_connection(url=url or gw.pg.owner_url) as conn:
                return await config_store.unfreeze_counter(
                    conn, k, tenant_id=tenant, operator_id=operator
                )

        with pytest.raises(config_store.OperatorConfigError, match="needs migration"):
            await unfreeze(key, org.tenant_id, gw.pg.app_url)  # S-20 via the operator path
        with pytest.raises(config_store.OperatorConfigError, match="own tenant"):
            await unfreeze(key, None)
        with pytest.raises(config_store.OperatorConfigError, match="own tenant"):
            await unfreeze(key, uuid.uuid4())
        with pytest.raises(config_store.OperatorConfigError, match="not allowed for a platform"):
            await unfreeze(day, org.tenant_id)
        with pytest.raises(config_store.OperatorConfigError, match="unknown budget counter"):
            await unfreeze("p:d:1999-01-01", None)
        assert (await counter(su, key))["frozen"] is True
        assert await unfreeze(key, org.tenant_id) == "unfrozen"
        assert await unfreeze(key, org.tenant_id) == "not_frozen"
        assert await unfreeze(day, None) == "not_frozen"  # platform path: context-free
        assert (await counter(su, key))["frozen"] is False
        [audit] = await audit_rows(su, "gateway.budget_unfrozen", key)
        assert (audit["actor_type"], audit["actor_id"], audit["tenant_id"]) == (
            "operator", operator, org.tenant_id)  # fmt: skip


# ------------------------------------------------------------------------------- CLI end-to-end


def _write(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


async def test_cli_load_activate_and_unfreeze(
    gw: GatewayEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    version = _vid("cli-cat")
    lines = "\n".join(f"{k} = {v!r}".replace("'", '"') for k, v in DEP.items())
    catalog_file = _write(
        tmp_path, "c.toml", f'version_id = "{version}"\n[[deployments]]\n{lines}\n'
    )
    platform = _vid("cli-plat")
    platform_file = _write(
        tmp_path, "p.toml",
        f'version_id = "{platform}"\ndaily_limit_units = {10**15}\n'
        f"monthly_limit_units = {10**16}\n",
    )  # fmt: skip
    monkeypatch.setenv("NEXUS_DATABASE_MIGRATION_URL", gw.pg.owner_url)

    def run(*argv: str) -> str:
        cli.main(list(argv))
        return capsys.readouterr().out

    await asyncio.to_thread(run, "catalog", "validate", catalog_file)  # warm import
    assert f"Loaded catalog {version} (not active" in await asyncio.to_thread(
        run, "catalog", "load", catalog_file)  # fmt: skip
    assert "already loaded" in await asyncio.to_thread(run, "catalog", "load", catalog_file)
    out = await asyncio.to_thread(run, "catalog", "activate", version)
    assert f"Activated catalog {version} (was test-catalog-1)" in out
    assert "already active" in await asyncio.to_thread(run, "catalog", "activate", version)
    assert "Loaded platform budget" in await asyncio.to_thread(
        run, "platform-budget", "load", platform_file)  # fmt: skip
    assert f"Activated platform budget {platform}" in await asyncio.to_thread(
        run, "platform-budget", "activate", platform)  # fmt: skip
    day = f"p:d:{await _today(gw)}"
    assert "was not frozen" in await asyncio.to_thread(
        run, "budgets", "unfreeze", "--counter", day)  # fmt: skip
    with pytest.raises(SystemExit, match="not allowed for a platform counter"):
        await asyncio.to_thread(run, "budgets", "unfreeze", "--counter", day,
                                "--tenant", str(uuid.uuid4()))  # fmt: skip
    with pytest.raises(SystemExit, match="does not exist"):
        await asyncio.to_thread(run, "catalog", "activate", "no-such-version")
    example = str(EXAMPLE_CATALOG)
    with pytest.raises(SystemExit, match="example version id"):
        await asyncio.to_thread(run, "catalog", "load", example)
    monkeypatch.setenv("NEXUS_DATABASE_MIGRATION_URL", gw.pg.app_url)
    with pytest.raises(SystemExit, match="needs migration credentials"):
        await asyncio.to_thread(run, "catalog", "activate", version)


async def _today(gw: GatewayEnv) -> str:
    async with superuser(gw.pg) as su:
        return str(await su.fetchval("SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD')"))
