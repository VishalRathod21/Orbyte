"""M1 closeout (step 9): migration paths, catalog-wide privileges, runtime escapes, route classes.

* Migrations: a clean database to head, and an **existing M0 database** (bootstrapped with the
  M0-committed bootstrap.sql, migrated to the M0 baseline 0001) upgraded to head. Both must end
  with identical least-privilege state; base <-> head round trips cleanly.
* Runtime role: every way ``nexus_app`` could try to step outside RLS fails.
* Routes: every route in the running app has a declared authentication class, and each class
  is enforced (401 unauthenticated; 403 for API keys on session-only routes).
"""

from __future__ import annotations

import asyncio
import dataclasses
import secrets
import subprocess
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import asyncpg
import pytest
from alembic import command
from fastapi.testclient import TestClient

from tests.integration.auth_support import Infra, app_client
from tests.integration.conftest import (
    BOOTSTRAP_SQL,
    REPO_ROOT,
    PostgresInfo,
    S3Info,
    alembic_config,
    run_bootstrap,
)
from tests.integration.helpers import create_org
from tests.integration.mgmt_support import key_headers, new_org, org_client
from tests.integration.security_catalog import HEAD, assert_runtime_role_locked_down

M0_COMMIT = "fcba74a"

# ---------------------------------------------------------------------------- fresh databases


async def _create_database(info: PostgresInfo) -> PostgresInfo:
    name = f"nexus_path_{secrets.token_hex(4)}"
    conn = await asyncpg.connect(info.superuser_dsn)
    try:
        await conn.execute(f'CREATE DATABASE "{name}" OWNER nexus_owner')
    finally:
        await conn.close()
    return dataclasses.replace(info, db=name)


async def _drop_database(info: PostgresInfo) -> None:
    conn = await asyncpg.connect(dataclasses.replace(info, db="postgres").superuser_dsn)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{info.db}" WITH (FORCE)')
    finally:
        await conn.close()


async def _bootstrap_with(info: PostgresInfo, sql: str) -> None:
    conn = await asyncpg.connect(
        info.superuser_dsn,
        server_settings={
            "nexus.owner_password": info.owner_password,
            "nexus.app_password": info.app_password,
        },
    )
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture
async def fresh(migrated_postgres: PostgresInfo) -> AsyncIterator[PostgresInfo]:
    info = await _create_database(migrated_postgres)
    try:
        yield info
    finally:
        await _drop_database(info)


async def _owner(info: PostgresInfo) -> asyncpg.Connection:
    return await asyncpg.connect(info.dsn("nexus_owner", info.owner_password))


async def _upgrade(info: PostgresInfo, revision: str) -> None:
    await asyncio.to_thread(command.upgrade, alembic_config(info.owner_url), revision)


async def _downgrade(info: PostgresInfo, revision: str) -> None:
    await asyncio.to_thread(command.downgrade, alembic_config(info.owner_url), revision)


async def _grant_snapshot(conn: asyncpg.Connection) -> list[tuple[str, str, str]]:
    rows = await conn.fetch(
        "SELECT table_name, column_name, privilege_type FROM information_schema.column_privileges "
        "WHERE grantee = 'nexus_app' AND table_schema = 'public' ORDER BY 1, 2, 3"
    )
    tables = await conn.fetch(
        "SELECT table_name, '*' AS column_name, privilege_type "
        "FROM information_schema.role_table_grants "
        "WHERE grantee = 'nexus_app' AND table_schema = 'public' ORDER BY 1, 3"
    )
    return [(r[0], r[1], r[2]) for r in [*rows, *tables]]


# ---------------------------------------------------------------------------- migration paths


async def test_clean_database_migrates_to_head_locked_down(fresh: PostgresInfo) -> None:
    await run_bootstrap(fresh)
    await _upgrade(fresh, "head")
    conn = await _owner(fresh)
    try:
        await assert_runtime_role_locked_down(conn)
    finally:
        await conn.close()


def _m0_bootstrap_sql() -> str:
    """bootstrap.sql exactly as committed in M0 (it has changed since: step 2 amendment)."""
    return subprocess.run(  # noqa: S603 - fixed arguments, local repository
        ["git", "show", f"{M0_COMMIT}:deploy/postgres/bootstrap.sql"],  # noqa: S607
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


async def test_existing_m0_database_upgrades_to_identical_locked_down_state(
    fresh: PostgresInfo, migrated_postgres: PostgresInfo
) -> None:
    """The M0 bootstrap granted table-wide DML and EXECUTE by default. A database created then
    must still end up with exactly the M1 least-privilege grants."""
    try:
        m0_bootstrap = await asyncio.to_thread(_m0_bootstrap_sql)
    except (OSError, subprocess.CalledProcessError) as exc:  # pragma: no cover - no git
        pytest.skip(f"M0 bootstrap.sql not available from git: {exc}")
    assert m0_bootstrap != BOOTSTRAP_SQL.read_text(encoding="utf-8")  # it really is the old one
    await _bootstrap_with(fresh, m0_bootstrap)
    await _upgrade(fresh, "0001")  # the M0 baseline
    conn = await _owner(fresh)
    try:
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0001"
    finally:
        await conn.close()
    await _upgrade(fresh, "0010")  # M1 head: needs nothing new from the bootstrap
    # M2 (approved D2): the current bootstrap is re-run before 0011, which needs its roles.
    await run_bootstrap(fresh)
    await _upgrade(fresh, "head")
    conn, reference = await _owner(fresh), await _owner(migrated_postgres)
    try:
        await assert_runtime_role_locked_down(conn)
        # Identical runtime grants to a database that was created at head.
        assert await _grant_snapshot(conn) == await _grant_snapshot(reference)
    finally:
        await conn.close()
        await reference.close()


async def test_m0_database_without_bootstrap_rerun_is_refused_at_0011(
    fresh: PostgresInfo,
) -> None:
    """0011's preflight refuses a database whose M2 role grants were never bootstrapped, instead
    of half-applying. (Roles are cluster-wide, so they exist; the per-database grants don't.)"""
    try:
        m0_bootstrap = await asyncio.to_thread(_m0_bootstrap_sql)
    except (OSError, subprocess.CalledProcessError) as exc:  # pragma: no cover - no git
        pytest.skip(f"M0 bootstrap.sql not available from git: {exc}")
    await _bootstrap_with(fresh, m0_bootstrap)
    await _upgrade(fresh, "0010")
    with pytest.raises(Exception, match=r"re-run bootstrap\.sql"):
        await _upgrade(fresh, "0011")
    conn = await _owner(fresh)
    try:
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0010"
    finally:
        await conn.close()


async def test_base_to_head_round_trip(fresh: PostgresInfo) -> None:
    await run_bootstrap(fresh)
    await _upgrade(fresh, "head")
    await _downgrade(fresh, "base")
    await _upgrade(fresh, "head")
    conn = await _owner(fresh)
    try:
        await assert_runtime_role_locked_down(conn)
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == HEAD
    finally:
        await conn.close()


async def test_shared_test_database_is_locked_down(owner_conn: asyncpg.Connection) -> None:
    await assert_runtime_role_locked_down(owner_conn)


# ---------------------------------------------------------------------------- runtime escapes


@pytest.fixture
async def app_conn(migrated_postgres: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(migrated_postgres.dsn("nexus_app", migrated_postgres.app_password))
    try:
        yield conn
    finally:
        await conn.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SET ROLE nexus_owner",
        "SET SESSION AUTHORIZATION nexus_owner",
        "SET session_replication_role = replica",
        "CREATE TABLE public.escape (id int)",
        "CREATE TEMP TABLE escape (id int)",
        "ALTER TABLE tenants DISABLE ROW LEVEL SECURITY",
        "ALTER TABLE tenants NO FORCE ROW LEVEL SECURITY",
        "ALTER TABLE audit_log DISABLE TRIGGER USER",
        "DROP POLICY tenants_select ON tenants",
        "TRUNCATE audit_log",
        "DELETE FROM tenants",
        "SELECT public.nexus_seed_system_roles()",
        "UPDATE alembic_version SET version_num = '0001'",
        "CREATE EXTENSION IF NOT EXISTS dblink",
    ],
)
async def test_runtime_role_cannot_step_outside_rls(app_conn: asyncpg.Connection, sql: str) -> None:
    with pytest.raises(asyncpg.PostgresError) as info:
        async with app_conn.transaction():
            await app_conn.execute(sql)
    assert info.value.sqlstate in {"42501", "42710"}, (sql, info.value.sqlstate, str(info.value))


async def test_runtime_role_cannot_grant_privileges(
    app_conn: asyncpg.Connection, owner_conn: asyncpg.Connection
) -> None:
    """PostgreSQL only WARNS when a grantor holds no grantable privilege; prove nothing moved."""
    async with app_conn.transaction():
        await app_conn.execute("GRANT SELECT, DELETE ON tenants, audit_log TO PUBLIC")
    for table in ("tenants", "audit_log"):
        for priv in ("SELECT", "DELETE"):
            assert not await owner_conn.fetchval(
                "SELECT has_table_privilege('public', $1, $2)", table, priv
            ), (table, priv)


async def test_row_security_cannot_be_switched_off(app_conn: asyncpg.Connection) -> None:
    """With row_security=off, a non-owner gets an error, never unfiltered rows."""
    async with app_conn.transaction():
        await app_conn.execute("SET LOCAL row_security = off")
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
            await app_conn.fetch("SELECT id FROM tenants")


async def test_raw_connection_without_context_sees_nothing(
    app_conn: asyncpg.Connection, app_db: Any
) -> None:
    await create_org(app_db, "raw")  # data exists...
    for table in ("tenants", "users", "memberships", "auth_sessions", "refresh_tokens",
                  "invitations", "api_keys", "audit_log"):  # fmt: skip
        assert await app_conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table
    # ...and a forged, malformed context is inert rather than an error-prone bypass.
    async with app_conn.transaction():
        await app_conn.execute("SELECT set_config('app.tenant_id', 'x'' OR 1=1 --', true)")
        assert await app_conn.fetchval("SELECT count(*) FROM tenants") == 0


# ---------------------------------------------------------------------------- route classes

PUBLIC = "public"
COOKIE = "refresh-cookie+csrf"
SESSION = "session-only"
SESSION_OR_KEY = "session-or-api-key"

# Plan §18.7 (as amended by steps 6-8). Every route of the app must appear here.
ROUTE_CLASSES: dict[tuple[str, str], str] = {
    ("GET", "/healthz"): PUBLIC,
    ("GET", "/readyz"): PUBLIC,
    ("GET", "/.well-known/jwks.json"): PUBLIC,
    ("POST", "/v1/auth/signup"): PUBLIC,
    ("POST", "/v1/auth/login"): PUBLIC,
    ("POST", "/v1/invitations/accept"): PUBLIC,
    ("POST", "/v1/auth/refresh"): COOKIE,
    ("POST", "/v1/auth/logout"): COOKIE,
    ("POST", "/v1/auth/switch-tenant"): SESSION,
    ("GET", "/v1/me"): SESSION,
    ("POST", "/v1/me/password"): SESSION,
    ("PATCH", "/v1/tenant"): SESSION,
    ("PATCH", "/v1/members/{membership_id}"): SESSION,
    ("DELETE", "/v1/members/{membership_id}"): SESSION,
    ("POST", "/v1/invitations"): SESSION,
    ("GET", "/v1/invitations"): SESSION,
    ("DELETE", "/v1/invitations/{invitation_id}"): SESSION,
    ("GET", "/v1/api-keys"): SESSION,
    ("POST", "/v1/api-keys"): SESSION,
    ("DELETE", "/v1/api-keys/{key_id}"): SESSION,
    ("GET", "/v1/audit-log"): SESSION,
    ("GET", "/v1/tenant"): SESSION_OR_KEY,
    ("GET", "/v1/members"): SESSION_OR_KEY,
    ("GET", "/v1/roles"): SESSION_OR_KEY,
    # G1 (ADR-0024): the LLM gateway, permission gateway:use.
    ("POST", "/v1/llm/chat"): SESSION_OR_KEY,
    ("GET", "/v1/llm/models"): SESSION_OR_KEY,
    # G2.1: documents, permissions documents:read / documents:write.
    ("POST", "/v1/documents"): SESSION_OR_KEY,
    ("GET", "/v1/documents"): SESSION_OR_KEY,
    ("GET", "/v1/documents/{document_id}"): SESSION_OR_KEY,
    ("DELETE", "/v1/documents/{document_id}"): SESSION_OR_KEY,
    # G2.2: request the ingestion again (documents:write).
    ("POST", "/v1/documents/{document_id}/ingestion"): SESSION_OR_KEY,
    # G2.4: document question answering (documents:read; chat:use to generate an answer).
    ("POST", "/v1/rag/query"): SESSION_OR_KEY,
    # G2.9: re-index recovery. Per document: documents:write (keys allowed); index status:
    # documents:read; workspace-wide: tenant:update, which API keys can never hold.
    ("POST", "/v1/documents/{document_id}/reindex"): SESSION_OR_KEY,
    ("GET", "/v1/documents/{document_id}/index-status"): SESSION_OR_KEY,
    ("POST", "/v1/documents/reindex"): SESSION,
    # G2.10: trust review (approve / quarantine): tenant:update, so user sessions only.
    ("POST", "/v1/documents/{document_id}/trust"): SESSION,
    # G3.5 A3: workspace re-screen: tenant:update, so user sessions only.
    ("POST", "/v1/documents/rescreen"): SESSION,
    # Phase 2 (ADR-0041): provider health (observability:read, keys of developer roles allowed);
    # workspace usage and cost (billing:read, owners and admins, user sessions only).
    ("GET", "/v1/llm/providers"): SESSION_OR_KEY,
    ("GET", "/v1/llm/usage"): SESSION,
    # Phase 3 (ADR-0042): conversations belong to a user: chat:use, user sessions only.
    ("POST", "/v1/conversations"): SESSION,
    ("GET", "/v1/conversations"): SESSION,
    ("GET", "/v1/conversations/{conversation_id}"): SESSION,
    ("PATCH", "/v1/conversations/{conversation_id}"): SESSION,
    ("DELETE", "/v1/conversations/{conversation_id}"): SESSION,
    ("POST", "/v1/conversations/{conversation_id}/messages"): SESSION,
    # Phase 5 (ADR-0044): agents and runs record the person who created them: user sessions only.
    ("GET", "/v1/agents"): SESSION,
    ("POST", "/v1/agents"): SESSION,
    ("GET", "/v1/agents/{agent_id}"): SESSION,
    ("PATCH", "/v1/agents/{agent_id}"): SESSION,
    ("POST", "/v1/agents/{agent_id}/runs"): SESSION,
    ("GET", "/v1/agent-runs"): SESSION,
    ("GET", "/v1/agent-runs/{run_id}"): SESSION,
    ("GET", "/v1/agent-runs/{run_id}/events"): SESSION,
    ("POST", "/v1/agent-runs/{run_id}/cancel"): SESSION,
    # Phase 6 (ADR-0045): tools are registered by and for signed-in users.
    ("GET", "/v1/tools/servers"): SESSION,
    ("GET", "/v1/tools/servers/{alias}/tools"): SESSION,
    ("POST", "/v1/tools"): SESSION,
    ("GET", "/v1/tools"): SESSION,
    ("PATCH", "/v1/tools/{tool_id}"): SESSION,
    # Phase 7 (ADR-0046): approvals are decided by people (approvals:decide).
    ("GET", "/v1/approvals"): SESSION,
    ("GET", "/v1/approvals/{approval_id}"): SESSION,
    ("POST", "/v1/approvals/{approval_id}/approve"): SESSION,
    ("POST", "/v1/approvals/{approval_id}/reject"): SESSION,
    # Phase 8 (ADR-0047): evaluations (evals:read / evals:write), user sessions only.
    ("POST", "/v1/evals/datasets"): SESSION,
    ("GET", "/v1/evals/datasets"): SESSION,
    ("GET", "/v1/evals/datasets/{dataset_id}"): SESSION,
    ("POST", "/v1/evals/datasets/{dataset_id}/runs"): SESSION,
    ("GET", "/v1/evals/runs"): SESSION,
    ("GET", "/v1/evals/runs/{run_id}"): SESSION,
    ("POST", "/v1/evals/runs/{run_id}/cancel"): SESSION,
    # Phase 9 (ADR-0048): tenant:update, which API keys can never hold.
    ("GET", "/v1/admin/overview"): SESSION,
    # Milestone 4.1: retention settings (read with tenant:read; owners change them).
    ("GET", "/v1/retention"): SESSION_OR_KEY,
    ("PUT", "/v1/retention"): SESSION,
}
# What an authorized API key gets for the empty probe body, where that is not 200: the chat route
# authenticates and authorizes first (401/403 otherwise), then refuses the empty body.
AUTHORIZED_KEY_STATUS: dict[tuple[str, str], int] = {
    ("POST", "/v1/llm/chat"): 422,
    # Authorized, then refused for what the empty probe is: no file name, an unknown id.
    ("POST", "/v1/documents"): 422,
    ("GET", "/v1/documents/{document_id}"): 404,
    ("DELETE", "/v1/documents/{document_id}"): 404,
    ("POST", "/v1/documents/{document_id}/ingestion"): 404,
    ("POST", "/v1/rag/query"): 422,
    ("POST", "/v1/documents/{document_id}/reindex"): 404,
    ("GET", "/v1/documents/{document_id}/index-status"): 404,
}


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


def _routes(client: TestClient) -> set[tuple[str, str]]:
    """Every API route, from the app's own OpenAPI document (covers lazily included routers)."""
    schema = client.app.openapi()  # type: ignore[attr-defined]
    return {
        (method.upper(), path)
        for path, operations in schema["paths"].items()
        for method in operations
        if method.upper() not in {"HEAD", "OPTIONS"}
    }


def _concrete(path: str) -> str:
    return (
        path.replace("{membership_id}", str(uuid.uuid4()))
        .replace("{invitation_id}", str(uuid.uuid4()))
        .replace("{key_id}", str(uuid.uuid4()))
        .replace("{document_id}", str(uuid.uuid4()))
    )


def test_every_route_has_a_declared_authentication_class(infra: Infra) -> None:
    with app_client(infra.settings()) as client:
        actual = _routes(client)
    assert actual == set(ROUTE_CLASSES), "classify new routes in ROUTE_CLASSES"


def test_authentication_classes_are_enforced(infra: Infra) -> None:
    with org_client(infra, ip="203.0.113.90") as client:
        org = new_org(client, with_roles=("owner",))
        key = key_headers(org.api_key("developer")["secret"])
        bad_key = {"X-API-Key": "nx_live_AAAAAAAAAAAA_" + "A" * 43}
        for (method, path), cls in ROUTE_CLASSES.items():
            url = _concrete(path)
            if cls == PUBLIC:
                continue
            anonymous = client.request(method, url, json={})
            if cls == COOKIE:
                assert anonymous.status_code in {401, 403}, (method, path, anonymous.status_code)
                continue
            assert anonymous.status_code == 401, (method, path, anonymous.status_code)
            assert client.request(method, url, headers=bad_key, json={}).status_code == 401
            with_key = client.request(method, url, headers=key, json={})
            if cls == SESSION:
                assert with_key.status_code == 403, (method, path, with_key.status_code)
            else:
                expected = AUTHORIZED_KEY_STATUS.get((method, path), 200)
                assert with_key.status_code == expected, (method, path, with_key.status_code)
            both = client.request(method, url, headers={**key, **org["owner"].headers}, json={})
            assert both.status_code == 400, (method, path)  # ambiguous credentials
