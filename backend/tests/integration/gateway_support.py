"""Shared fixtures and helpers for the M2 gateway database tests (migration 0011).

Roles under test:
* ``nexus_app``: a real login (the runtime role).
* ``nexus_recon`` and ``nexus_ledger``: a superuser connection that ``SET ROLE``s to them. Privilege
  checks and RLS then use that role exactly (``current_user``); ``nexus_ledger`` is NOLOGIN, so this
  is the only way to exercise it directly.
* ``nexus_owner``: the migration role (catalog loading, activation, unfreeze).

Test-only harness operations run as the superuser and say so: moving an attempt's clock into the
past (``session_replication_role = replica`` bypasses the immutability trigger) and corrupting a
counter to provoke an invariant mismatch. Nothing in the application can do either.
"""

from __future__ import annotations

import dataclasses
import hashlib
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

import asyncpg
import pytest

from nexus.core.db import create_engine
from nexus.core.tenancy import TenantDatabase
from tests.conftest import build_settings
from tests.integration.conftest import PostgresInfo
from tests.integration.helpers import Org, create_org

CATALOG: Final = "test-catalog-1"
PLATFORM: Final = "test-platform-1"
DAILY_CEILING: Final = 10**15
MONTHLY_CEILING: Final = 10**16
# dep-a: cw 1000, max_out 100, prices (pUSD/token) in 1000, cached 100, out 4000.
# Reservation at max_tokens=100: max(1000*1000, 900*1000 + 100*4000) = 1,300,000 pUSD = 1300 nUSD.
DEP_A_RESERVED_100: Final = 1300
DEPLOYMENTS: Final = (
    # deployment_id, alias, priority, cw, max_out, p_in, p_cached, p_out
    ("dep-a", "chat-test", 0, 1000, 100, 1000, 100, 4000),
    ("dep-small", "chat-small", 0, 100, 10, 1000, 100, 1000),
)


@asynccontextmanager
async def superuser(pg: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(pg.superuser_dsn)
    try:
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def as_role(pg: PostgresInfo, role: str) -> AsyncIterator[asyncpg.Connection]:
    """A connection whose current_user is ``role`` (superuser SET ROLE; see module docstring)."""
    conn = await asyncpg.connect(pg.superuser_dsn)
    try:
        await conn.execute(f"SET ROLE {role}")
        assert await conn.fetchval("SELECT current_user") == role
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def app_connection(pg: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(pg.dsn("nexus_app", pg.app_password))
    try:
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def owner_connection(pg: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(pg.dsn("nexus_owner", pg.owner_password))
    try:
        yield conn
    finally:
        await conn.close()


async def set_ctx(
    conn: asyncpg.Connection, tenant: uuid.UUID | None, user: uuid.UUID | None = None
) -> None:
    """Transaction-local tenant context, exactly like TenantDatabase.scoped()."""
    await conn.execute(
        "SELECT set_config('app.tenant_id', $1, true), set_config('app.user_id', $2, true)",
        str(tenant) if tenant else "",
        str(user) if user else "",
    )


async def ensure_catalog(owner: asyncpg.Connection) -> None:
    """Load and activate the test catalog and platform budget (idempotent, migration role)."""
    async with owner.transaction():
        await owner.execute(
            "INSERT INTO catalog_versions (version_id, checksum) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING",
            CATALOG, hashlib.sha256(CATALOG.encode()).digest(),
        )  # fmt: skip
        for dep, alias, prio, cw, out, p_in, p_cached, p_out in DEPLOYMENTS:
            await owner.execute(
                "INSERT INTO catalog_deployments (version_id, deployment_id, alias, priority, "
                "provider, model, context_window, max_output_tokens, price_in_pusd, "
                "price_cached_in_pusd, price_out_pusd) "
                "VALUES ($1, $2, $3, $4, 'fake', $2, $5, $6, $7, $8, $9) ON CONFLICT DO NOTHING",
                CATALOG, dep, alias, prio, cw, out, p_in, p_cached, p_out,
            )  # fmt: skip
        await owner.execute(
            "INSERT INTO platform_budget_versions (version_id, daily_limit_units, "
            "monthly_limit_units) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
            PLATFORM, DAILY_CEILING, MONTHLY_CEILING,
        )  # fmt: skip
        await activate(owner, catalog=CATALOG, platform=PLATFORM)


async def activate(
    owner: asyncpg.Connection, *, catalog: str | None = None, platform: str | None = None
) -> None:
    if catalog:
        await owner.execute(
            "INSERT INTO catalog_active (id, version_id) VALUES (1, $1) "
            "ON CONFLICT (id) DO UPDATE SET version_id = EXCLUDED.version_id",
            catalog,
        )
    if platform:
        await owner.execute(
            "INSERT INTO platform_budget_active (id, version_id) VALUES (1, $1) "
            "ON CONFLICT (id) DO UPDATE SET version_id = EXCLUDED.version_id",
            platform,
        )


@dataclasses.dataclass(frozen=True)
class GatewayEnv:
    pg: PostgresInfo
    db: TenantDatabase

    async def org(self, label: str) -> Org:
        return await create_org(self.db, label)


@asynccontextmanager
async def gateway_env(pg: PostgresInfo) -> AsyncIterator[GatewayEnv]:
    engine = create_engine(build_settings(database_url=pg.app_url))
    try:
        async with owner_connection(pg) as owner:
            await ensure_catalog(owner)
        yield GatewayEnv(pg, TenantDatabase(engine))
    finally:
        await engine.dispose()


@pytest.fixture
async def gw(migrated_postgres: PostgresInfo) -> AsyncIterator[GatewayEnv]:
    async with gateway_env(migrated_postgres) as env:
        yield env


# ------------------------------------------------------------------------------ ledger actions


def new_id() -> uuid.UUID:
    return uuid.uuid4()


async def admit(
    conn: asyncpg.Connection,
    org: Org,
    *,
    as_key: bool = False,
    deployment: str = "dep-a",
    max_tokens: int = 100,
    stream: bool = False,
    attempt_id: uuid.UUID | None = None,
) -> asyncpg.Record:
    """One admission transaction as nexus_app (user or API-key principal). Returns the intent."""
    attempt_id = attempt_id or new_id()
    async with conn.transaction():
        await set_ctx(conn, org.tenant_id, None if as_key else org.owner_id)
        row = await conn.fetchrow(
            "INSERT INTO llm_attempts (attempt_id, tenant_id, request_id, attempt_no, actor_type, "
            "user_id, api_key_id, deployment_id, max_tokens_requested, stream) "
            "VALUES ($1, $2, $3, 1, $4, $5, $6, $7, $8, $9) "
            "RETURNING attempt_id, reserved_units, max_tokens_effective, counter_keys, "
            "expires_at, created_at, catalog_version",
            attempt_id, org.tenant_id, f"req-{secrets.token_hex(6)}",
            "api_key" if as_key else "user", None if as_key else org.owner_id,
            org.api_key_id if as_key else None, deployment, max_tokens, stream,
        )  # fmt: skip
    assert row is not None
    return row


async def settle(
    conn: asyncpg.Connection,
    org: Org,
    attempt_id: uuid.UUID,
    *,
    usage_source: str = "provider_reported",
    tokens: tuple[int | None, int | None, int | None] = (10, 0, 10),
    status: str = "succeeded",
) -> asyncpg.Record:
    """Record a provider result as nexus_app; returns the stored outcome (RLS-visible to app)."""
    async with conn.transaction():
        await set_ctx(conn, org.tenant_id, org.owner_id)
        row = await conn.fetchrow(
            "INSERT INTO llm_attempt_outcomes (attempt_id, tenant_id, kind, status, usage_source, "
            "input_tokens, cached_input_tokens, output_tokens) "
            "VALUES ($1, $2, 'provider_result', $3, $4, $5, $6, $7) RETURNING *",
            attempt_id, org.tenant_id, status, usage_source, *tokens,
        )  # fmt: skip
    assert row is not None
    return row


async def expire_attempt(su: asyncpg.Connection, attempt_id: uuid.UUID) -> None:
    """TEST HARNESS (superuser only): move an attempt's clock an hour into the past."""
    async with su.transaction():
        await su.execute("SET LOCAL session_replication_role = replica")
        await su.execute(
            "UPDATE llm_attempts SET created_at = created_at - interval '1 hour', "
            "expires_at = expires_at - interval '1 hour' WHERE attempt_id = $1",
            attempt_id,
        )


async def corrupt_counter(su: asyncpg.Connection, key: str, delta: int = 1) -> None:
    """TEST HARNESS (superuser only): make a counter disagree with the ledger."""
    await su.execute(
        "UPDATE budget_counters SET total_units = total_units + $2 WHERE counter_key = $1",
        key,
        delta,
    )


async def counter(su: asyncpg.Connection, key: str) -> asyncpg.Record:
    row = await su.fetchrow("SELECT * FROM budget_counters WHERE counter_key = $1", key)
    assert row is not None, key
    return row


async def add_budget(
    conn: asyncpg.Connection,
    org: Org,
    *,
    limit: int,
    period: str = "month",
    api_key: bool = False,
) -> uuid.UUID:
    budget_id = new_id()
    async with conn.transaction():
        await set_ctx(conn, org.tenant_id, org.owner_id)
        await conn.execute(
            "INSERT INTO budgets (id, tenant_id, scope_kind, api_key_id, period, limit_units, "
            "created_by) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            budget_id, org.tenant_id, "api_key" if api_key else "tenant",
            org.api_key_id if api_key else None, period, limit, org.owner_id,
        )  # fmt: skip
    return budget_id


async def audit_rows(su: asyncpg.Connection, action: str, resource_id: str) -> list[asyncpg.Record]:
    return list(
        await su.fetch(
            "SELECT * FROM audit_log WHERE action = $1 AND resource_id = $2 ORDER BY created_at",
            action,
            resource_id,
        )
    )


def _keys(row: asyncpg.Record) -> list[str]:
    return [str(k) for k in row["counter_keys"]]


def platform_keys(row: asyncpg.Record) -> list[str]:
    return [k for k in _keys(row) if k.startswith("p:")]


def tenant_key(row: asyncpg.Record) -> str:
    return next(k for k in _keys(row) if k.startswith("t:"))
