"""Milestone 5 security review: the boundaries of ``nexus_dispatch``, the platform-only functions
of migration 0029 and the reconciler's workspace context. Negative tests only: what must fail.

Real PostgreSQL. The runtime role is used exactly as the application uses it (``nexus_app``
connections, transaction-local context); catalog facts are read as the superuser.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest
from alembic import command
from testcontainers.postgres import PostgresContainer

from nexus.core.tenancy import TenantDatabase
from nexus.modules.dispatch import repository as repo
from nexus.modules.dispatch.recovery import (
    QueueDepth,
    RecoveryPolicy,
    Republish,
    TaskReconciler,
    platform_context,
    recovery_context,
)
from tests.integration import conftest as integration_conftest
from tests.integration.conftest import (
    BOOTSTRAP_SQL,
    PostgresInfo,
    alembic_config,
    run_bootstrap,
)
from tests.integration.gateway_support import app_connection, as_role, set_ctx, superuser
from tests.integration.helpers import create_org
from tests.integration.security_catalog import assert_runtime_role_locked_down

NIL = uuid.UUID(int=0)
DISPATCH = "nexus_dispatch"

# Everything nexus_dispatch may touch. Anything else in the database is out of its reach.
TABLE_PRIVILEGES = {
    ("scheduled_job_runs", "DELETE"), ("scheduled_job_runs", "INSERT"),
    ("scheduled_job_runs", "SELECT"), ("scheduled_job_runs", "UPDATE"),
    ("scheduled_jobs", "INSERT"), ("scheduled_jobs", "SELECT"), ("scheduled_jobs", "UPDATE"),
    ("task_recovery", "DELETE"), ("task_recovery", "SELECT"),
}  # fmt: skip
COLUMN_PRIVILEGES = {
    ("tenants", "SELECT"): {"id", "status"},
    ("agent_runs", "SELECT"): {"id", "tenant_id", "status", "created_at", "heartbeat_at",
                               "step_count"},
    ("eval_runs", "SELECT"): {"id", "tenant_id", "status", "created_at", "started_at"},
    ("eval_results", "SELECT"): {"tenant_id", "run_id", "created_at"},
    ("document_ingestions", "SELECT"): {"tenant_id", "document_id", "status", "attempts",
                                        "updated_at"},
    ("task_recovery", "UPDATE"): {"resolved_at", "last_outcome", "updated_at"},
}  # fmt: skip
PLATFORM_CALLS = (
    "SELECT * FROM nexus_recovery_scan(10, 120, 300, 120, 1800, 600, 900)",
    "SELECT nexus_recovery_resolve()",
    "SELECT * FROM nexus_schedule_claim('[]'::jsonb, 'x', 60)",
    "SELECT nexus_schedule_mark(gen_random_uuid(), 'running', NULL)",
    "SELECT * FROM nexus_schedule_status()",
)


# ================================================================== the role


async def test_the_dispatch_role_holds_exactly_the_reviewed_privileges(
    migrated_postgres: PostgresInfo,
) -> None:
    async with superuser(migrated_postgres) as su:
        tables = await su.fetch(
            "SELECT c.relname, a.privilege_type FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(c.relacl) a "
            "WHERE a.grantee = $1::regrole AND n.nspname NOT IN ('pg_catalog', "
            "'information_schema')",
            DISPATCH,
        )
        columns = await su.fetch(
            "SELECT c.relname, t.attname, a.privilege_type FROM pg_attribute t "
            "JOIN pg_class c ON c.oid = t.attrelid, aclexplode(t.attacl) a "
            "WHERE a.grantee = $1::regrole",
            DISPATCH,
        )
        owned_relations = await su.fetchval(
            "SELECT count(*) FROM pg_class WHERE relowner = $1::regrole", DISPATCH
        )
        owned_functions = await su.fetch(
            "SELECT proname FROM pg_proc WHERE proowner = $1::regrole", DISPATCH
        )
        schema_create = await su.fetchval(
            "SELECT has_schema_privilege($1, 'public', 'CREATE')", DISPATCH
        )
        database = await su.fetchrow(
            "SELECT has_database_privilege($1, current_database(), 'CONNECT') AS connect, "
            "has_database_privilege($1, current_database(), 'CREATE') AS create_, "
            "has_database_privilege($1, current_database(), 'TEMPORARY') AS temp",
            DISPATCH,
        )
    assert {(r["relname"], r["privilege_type"]) for r in tables} == TABLE_PRIVILEGES
    found: dict[tuple[str, str], set[str]] = {}
    for r in columns:
        found.setdefault((r["relname"], r["privilege_type"]), set()).add(r["attname"])
    assert found == COLUMN_PRIVILEGES
    assert owned_relations == 0
    assert {r["proname"] for r in owned_functions} == {
        "nexus_recovery_scan", "nexus_recovery_resolve", "nexus_schedule_claim",
        "nexus_schedule_mark", "nexus_schedule_status",
    }  # fmt: skip
    assert schema_create is False
    # It never logs in, so CONNECT is moot; it was never granted, and nor was anything else.
    assert dict(database) == {"connect": False, "create_": False, "temp": False}


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM documents",
        "SELECT content FROM document_chunks",
        "SELECT * FROM api_keys",
        "SELECT * FROM users",
        "SELECT * FROM memberships",
        "SELECT * FROM refresh_tokens",
        "SELECT * FROM audit_log",
        "SELECT * FROM approval_requests",
        "SELECT * FROM agent_run_events",
        "SELECT * FROM conversations",
        "SELECT * FROM retention_purge_log",
        "SELECT name FROM tenants",
        "SELECT slug FROM tenants",
        "SELECT * FROM tenants",
        "SELECT input FROM agent_runs",
        "SELECT output FROM agent_runs",
        "SELECT checkpoint FROM agent_runs",
        "SELECT created_by FROM agent_runs",
        "SELECT * FROM eval_results",
        "SELECT * FROM eval_runs",
        "SELECT error_code FROM document_ingestions",
        "UPDATE agent_runs SET status = 'cancelled'",
        "UPDATE tenants SET status = 'suspended'",
        "UPDATE document_ingestions SET status = 'failed'",
        "DELETE FROM agent_runs",
        "DELETE FROM scheduled_jobs",
        "INSERT INTO task_recovery (tenant_id, kind, target_id, fingerprint) "
        "VALUES (gen_random_uuid(), 'agent_queued', gen_random_uuid(), 'queued')",
        "UPDATE task_recovery SET attempts = 0",
        "UPDATE task_recovery SET terminal_at = NULL",
        "CREATE TABLE public.dispatch_probe (x int)",
        "CREATE TEMP TABLE dispatch_probe (x int)",
    ],
)
async def test_the_dispatch_role_cannot_reach_content_credentials_or_other_state(
    migrated_postgres: PostgresInfo, statement: str
) -> None:
    """Even acting directly as nexus_dispatch (which nobody can: see the next test)."""
    async with as_role(migrated_postgres, DISPATCH) as conn:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute(statement)


async def test_the_dispatch_role_reads_only_ids_and_states(
    migrated_postgres: PostgresInfo,
) -> None:
    async with as_role(migrated_postgres, DISPATCH) as conn:
        await conn.fetch("SELECT id, status FROM tenants LIMIT 1")
        await conn.fetch("SELECT id, tenant_id, status, heartbeat_at FROM agent_runs LIMIT 1")
        await conn.fetch("SELECT document_id, status, attempts FROM document_ingestions LIMIT 1")


async def test_nobody_can_log_in_as_or_become_the_dispatch_role(
    migrated_postgres: PostgresInfo,
) -> None:
    pg = migrated_postgres
    for password in ("", pg.app_password, pg.owner_password):
        with pytest.raises(asyncpg.PostgresError):
            await asyncpg.connect(pg.dsn(DISPATCH, password), timeout=10)
    async with app_connection(pg) as conn:
        for statement in (
            f"SET ROLE {DISPATCH}",
            f"SET SESSION AUTHORIZATION {DISPATCH}",
            f"GRANT {DISPATCH} TO nexus_app",
            f"ALTER ROLE {DISPATCH} LOGIN",
            "ALTER FUNCTION nexus_recovery_scan(integer, integer, integer, integer, integer, "
            "integer, integer) OWNER TO nexus_app",
            "ALTER FUNCTION nexus_schedule_status() SECURITY INVOKER",
            "DROP FUNCTION nexus_recovery_resolve()",
            "CREATE OR REPLACE FUNCTION public.nexus_dispatch_require_platform() RETURNS void "
            "LANGUAGE sql AS 'SELECT'",
            "CREATE POLICY p ON task_recovery FOR ALL TO nexus_app USING (true)",
            "ALTER TABLE task_recovery DISABLE ROW LEVEL SECURITY",
            "GRANT SELECT ON scheduled_jobs TO nexus_app",
        ):
            try:
                await conn.execute(statement)
            except (asyncpg.InsufficientPrivilegeError, asyncpg.InvalidGrantOperationError):
                continue
            raise AssertionError(f"not refused: {statement}")
        # PostgreSQL answers a GRANT without the grant option with a warning, not an error:
        # nothing is granted.
        await conn.execute("GRANT EXECUTE ON FUNCTION nexus_schedule_status() TO PUBLIC")
    async with superuser(pg) as su:
        assert not await su.fetchval(
            "SELECT has_function_privilege('nexus_recon', 'nexus_schedule_status()', 'EXECUTE')"
        )
        assert not await su.fetchval(
            "SELECT has_table_privilege('nexus_app', 'scheduled_jobs', 'SELECT')"
        )
    # The other login roles cannot call the functions at all.
    for role in ("nexus_recon", "nexus_purge"):
        async with as_role(pg, role) as conn:
            for call in PLATFORM_CALLS:
                async with conn.transaction():
                    await set_ctx(conn, NIL)
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        async with conn.transaction():
                            await conn.execute(call)


# ================================================================== the platform context


@pytest.mark.parametrize("who", ["user", "api_key_or_task", "nil_tenant_with_user", "none"])
async def test_every_dispatch_function_refuses_every_context_but_the_platforms(
    migrated_postgres: PostgresInfo, app_db: TenantDatabase, who: str
) -> None:
    """Whatever purpose application code declares, the database sees only the tenant and the
    user: a request (user or API key) and a workspace task never pass."""
    org = await create_org(app_db, "dsec")
    tenant, user = {
        "user": (org.tenant_id, org.owner_id),
        "api_key_or_task": (org.tenant_id, None),
        "nil_tenant_with_user": (NIL, org.owner_id),
        "none": (None, None),
    }[who]
    async with app_connection(migrated_postgres) as conn:
        for call in PLATFORM_CALLS:
            tx = conn.transaction()
            await tx.start()
            try:
                await set_ctx(conn, tenant, user)
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="platform context"):
                    await conn.execute(call)
            finally:
                await tx.rollback()


async def test_the_platform_context_sees_no_workspace_data_and_no_schedule_tables(
    migrated_postgres: PostgresInfo, app_db: TenantDatabase
) -> None:
    org = await create_org(app_db, "dsec")
    assert org.tenant_id != NIL
    async with app_connection(migrated_postgres) as conn:
        async with conn.transaction():
            await set_ctx(conn, NIL)
            for table in ("tenants", "users", "memberships", "api_keys", "documents",
                          "document_chunks", "agent_runs", "eval_runs", "approval_requests",
                          "task_recovery", "audit_log"):  # fmt: skip
                assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table
        for statement in (
            "SELECT * FROM scheduled_jobs",
            "SELECT * FROM scheduled_job_runs",
            "INSERT INTO scheduled_jobs (name, task, interval_seconds, max_runtime_seconds, "
            "next_run_at) VALUES ('x', 'nexus.system.recover_tasks', 60, 60, now())",
            "UPDATE scheduled_jobs SET enabled = false",
            "UPDATE scheduled_job_runs SET status = 'succeeded'",
            "DELETE FROM scheduled_job_runs",
            "DELETE FROM scheduled_jobs",
            "DELETE FROM task_recovery",
            "TRUNCATE task_recovery",
        ):
            tx = conn.transaction()
            await tx.start()
            try:
                await set_ctx(conn, NIL)
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(statement)
            finally:
                await tx.rollback()


async def test_the_schedule_functions_refuse_invalid_input(
    migrated_postgres: PostgresInfo,
) -> None:
    async with app_connection(migrated_postgres) as conn:
        for call in (
            "SELECT * FROM nexus_schedule_claim('{}'::jsonb, 'x', 60)",
            "SELECT * FROM nexus_schedule_claim('[]'::jsonb, '', 60)",
            "SELECT * FROM nexus_schedule_claim('[]'::jsonb, NULL, 60)",
            "SELECT nexus_schedule_mark(gen_random_uuid(), 'lost', NULL)",
            "SELECT nexus_schedule_mark(gen_random_uuid(), 'claimed', NULL)",
            # A task outside the nexus namespace can never be scheduled (table constraint).
            """SELECT * FROM nexus_schedule_claim('[{"name": "x-evil", "task": "os.system",
               "interval_seconds": 60, "max_runtime_seconds": 60}]'::jsonb, 'x', 60)""",
        ):
            tx = conn.transaction()
            await tx.start()
            try:
                await set_ctx(conn, NIL)
                with pytest.raises(
                    (asyncpg.InvalidParameterValueError, asyncpg.CheckViolationError)
                ):
                    await conn.execute(call)
            finally:
                await tx.rollback()


# ================================================================== cross-workspace


async def _stranded_run(pg: PostgresInfo, tenant_id: uuid.UUID, owner_id: uuid.UUID) -> uuid.UUID:
    """A queued run, 30 days old (inserted as the superuser; its agent is irrelevant here)."""
    run_id = uuid.uuid4()
    async with superuser(pg) as su, su.transaction():
        await su.execute("SET LOCAL session_replication_role = replica")
        await su.execute(
            "INSERT INTO agent_runs (id, tenant_id, agent_id, agent_version, status, input, "
            "created_by, created_at) VALUES ($1, $2, gen_random_uuid(), 1, 'queued', "
            "'secret question', $3, clock_timestamp() - interval '30 days')",
            run_id, tenant_id, owner_id,
        )  # fmt: skip
    return run_id


async def _remove_runs(pg: PostgresInfo, *run_ids: uuid.UUID) -> None:
    async with superuser(pg) as su, su.transaction():
        await su.execute("SET LOCAL session_replication_role = replica")
        await su.execute("DELETE FROM task_recovery WHERE target_id = ANY($1)", list(run_ids))
        await su.execute("DELETE FROM agent_runs WHERE id = ANY($1)", list(run_ids))


async def test_a_workspace_cannot_see_claim_or_alter_another_workspaces_recovery(
    migrated_postgres: PostgresInfo, app_db: TenantDatabase
) -> None:
    pg = migrated_postgres
    a, b = await create_org(app_db, "dsa"), await create_org(app_db, "dsb")
    run_a = await _stranded_run(pg, a.tenant_id, a.owner_id)
    run_b = await _stranded_run(pg, b.tenant_id, b.owner_id)
    try:
        # B's own reconciler decision leaves a recovery row in B.
        async with app_db.scoped(recovery_context(b.tenant_id)) as session:
            await repo.lock_recovery(session, "agent_queued", run_b, "queued")

        async with app_connection(pg) as conn:
            async with conn.transaction():
                await set_ctx(conn, a.tenant_id)  # workspace A (a task or an API key)
                assert await conn.fetchval("SELECT count(*) FROM task_recovery") == 0
                assert await conn.fetchval(
                    "SELECT count(*) FROM agent_runs WHERE id = $1", run_b) == 0  # fmt: skip
                # The fingerprint helper runs with A's rights: B's run does not exist for it,
                # even when A names B's workspace explicitly.
                for tenant in (a.tenant_id, b.tenant_id):
                    assert await conn.fetchval(
                        "SELECT nexus_recovery_state($1, 'agent_queued', $2)", tenant, run_b
                    ) is None  # fmt: skip
                assert await conn.fetchval(
                    "SELECT nexus_recovery_state($1, 'agent_queued', $2)", a.tenant_id, run_a
                ) == "queued"  # fmt: skip
                changed = await conn.execute(
                    "UPDATE task_recovery SET attempts = 99, terminal_at = clock_timestamp() "
                    "WHERE target_id = $1", run_b)  # fmt: skip
                assert changed == "UPDATE 0"
            for statement, args in (
                ("INSERT INTO task_recovery (tenant_id, kind, target_id, fingerprint, "
                 "next_attempt_at) VALUES ($1, 'agent_queued', $2, 'queued', clock_timestamp())",
                 (b.tenant_id, uuid.uuid4())),
                # Its own rows: the identity columns and the first-seen time are not writable.
                ("UPDATE task_recovery SET tenant_id = $1", (b.tenant_id,)),
                ("UPDATE task_recovery SET first_seen_at = clock_timestamp()", ()),
                ("DELETE FROM task_recovery WHERE target_id = $1", (run_b,)),
            ):  # fmt: skip
                tx = conn.transaction()
                await tx.start()
                try:
                    await set_ctx(conn, a.tenant_id)
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.execute(statement, *args)
                finally:
                    await tx.rollback()

        async with superuser(pg) as su:
            row = await su.fetchrow("SELECT attempts, terminal_at FROM task_recovery "
                                    "WHERE target_id = $1", run_b)  # fmt: skip
        assert (row["attempts"], row["terminal_at"]) == (0, None)
    finally:
        await _remove_runs(pg, run_a, run_b)


async def test_a_forged_candidate_never_reaches_another_workspaces_task(
    migrated_postgres: PostgresInfo, app_db: TenantDatabase
) -> None:
    """The reconciler acts on a candidate only inside the candidate's own workspace context: a
    candidate naming workspace A and a task of workspace B finds nothing, publishes nothing and
    ends nothing, even when its attempts are exhausted."""
    pg = migrated_postgres
    a, b = await create_org(app_db, "dsa"), await create_org(app_db, "dsb")
    run_b = await _stranded_run(pg, b.tenant_id, b.owner_id)
    published: list[Republish] = []

    async def publish(plan: Republish) -> None:
        published.append(plan)

    async def backlog(task: str) -> QueueDepth | None:
        return None

    try:
        # The scan itself returns ids, kinds and states only.
        async with app_db.scoped(platform_context()) as session:
            found = await repo.scan(session, limit=1000, thresholds=RecoveryPolicy().thresholds())
        real = [c for c in found if c.target_id == run_b]
        assert [(c.kind, c.tenant_id, c.fingerprint) for c in real] == [
            ("agent_queued", b.tenant_id, "queued")
        ]
        assert set(repo.Candidate.__slots__) == {"kind", "tenant_id", "target_id", "fingerprint",
                                                 "since"}  # fmt: skip

        since = datetime.now(UTC)
        policy = RecoveryPolicy(max_attempts=1, backoff=0, backoff_max=0)
        rec = TaskReconciler(app_db, publish=publish, backlog=backlog, policy=policy)
        forged = repo.Candidate("agent_queued", a.tenant_id, run_b, "queued", since)
        assert [await rec.handle(forged) for _ in range(3)] == ["gone", "gone", "gone"]
        nil = repo.Candidate("agent_queued", NIL, run_b, "queued", since)
        assert await rec.handle(nil) == "tenant_inactive"
        unknown = repo.Candidate("agent_queued", uuid.uuid4(), run_b, "queued", since)
        assert await rec.handle(unknown) == "tenant_inactive"
        assert published == []
        async with superuser(pg) as su:
            assert await su.fetchval("SELECT status FROM agent_runs WHERE id = $1",
                                     run_b) == "queued"  # fmt: skip
            assert await su.fetchval("SELECT count(*) FROM task_recovery WHERE target_id = $1",
                                     run_b) == 0  # fmt: skip
    finally:
        await _remove_runs(pg, run_b)


async def test_a_suspended_workspace_is_neither_scanned_nor_recovered(
    migrated_postgres: PostgresInfo, app_db: TenantDatabase
) -> None:
    pg = migrated_postgres
    org = await create_org(app_db, "dsus")
    run_id = await _stranded_run(pg, org.tenant_id, org.owner_id)
    try:
        async with superuser(pg) as su, su.transaction():
            await su.execute("SET LOCAL session_replication_role = replica")
            await su.execute("UPDATE tenants SET status = 'suspended' WHERE id = $1", org.tenant_id)
        async with app_db.scoped(platform_context()) as session:
            found = await repo.scan(session, limit=1000, thresholds=RecoveryPolicy().thresholds())
        assert [c for c in found if c.target_id == run_id] == []

        async def never(plan: Any) -> None:
            raise AssertionError("published for a suspended workspace")

        async def backlog(task: str) -> QueueDepth | None:
            return None

        rec = TaskReconciler(app_db, publish=never, backlog=backlog, policy=RecoveryPolicy())
        stale = repo.Candidate("agent_queued", org.tenant_id, run_id, "queued", datetime.now(UTC))
        assert await rec.handle(stale) == "tenant_inactive"
    finally:
        await _remove_runs(pg, run_id)


# ================================================================== the migration


def _sql(info: PostgresInfo, statement: str) -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        conn = await asyncpg.connect(info.superuser_dsn)
        try:
            return [dict(r) for r in await conn.fetch(statement)]
        finally:
            await conn.close()

    return asyncio.run(go())


def _version(info: PostgresInfo) -> str:
    return str(_sql(info, "SELECT version_num FROM alembic_version")[0]["version_num"])


def test_migration_0029_refuses_an_unsafe_or_missing_bootstrap_and_round_trips() -> None:
    """A separate disposable PostgreSQL, bootstrapped as before Milestone 5 (no nexus_dispatch):
    0029 refuses, changing nothing, until bootstrap.sql has been re-run; every unsafe variant of
    the role is refused too. Then: upgrade, lock-down, downgrade to 0028, upgrade again."""
    pw = secrets.token_urlsafe(16)
    with PostgresContainer(
        integration_conftest.POSTGRES_IMAGE, username="postgres", password=pw, dbname="nexus",
        driver=None,
    ) as ct:  # fmt: skip
        info = PostgresInfo(
            ct.get_container_host_ip(), int(ct.get_exposed_port(5432)), "nexus", pw,
            secrets.token_urlsafe(16), secrets.token_urlsafe(16), secrets.token_urlsafe(24),
        )  # fmt: skip
        cfg = alembic_config(info.owner_url)
        asyncio.run(run_bootstrap(info))
        # As a pre-Milestone-5 deployment: everything but the new role.
        _sql(info, "REVOKE USAGE ON SCHEMA public FROM nexus_dispatch")
        _sql(info, "DROP ROLE nexus_dispatch")
        command.upgrade(cfg, "0028")

        def refused(match: str) -> None:
            with pytest.raises(Exception, match=match):
                command.upgrade(cfg, "head")
            assert _version(info) == "0028"
            assert _sql(info, "SELECT count(*) AS n FROM pg_class WHERE relname IN "
                              "('task_recovery', 'scheduled_jobs', 'scheduled_job_runs')"
                        )[0]["n"] == 0  # fmt: skip

        refused("requires the role nexus_dispatch")
        _sql(info, "CREATE ROLE nexus_dispatch NOLOGIN NOINHERIT")
        refused("must be able to SET ROLE nexus_dispatch")
        _sql(info, "GRANT nexus_dispatch TO nexus_owner WITH INHERIT FALSE, SET TRUE")
        for unsafe, undo in (
            ("ALTER ROLE nexus_dispatch LOGIN", "ALTER ROLE nexus_dispatch NOLOGIN"),
            ("ALTER ROLE nexus_dispatch BYPASSRLS", "ALTER ROLE nexus_dispatch NOBYPASSRLS"),
            ("ALTER ROLE nexus_dispatch SUPERUSER", "ALTER ROLE nexus_dispatch NOSUPERUSER"),
            ("ALTER ROLE nexus_dispatch CREATEROLE", "ALTER ROLE nexus_dispatch NOCREATEROLE"),
            ("ALTER ROLE nexus_dispatch INHERIT", "ALTER ROLE nexus_dispatch NOINHERIT"),
            ("ALTER ROLE nexus_dispatch REPLICATION", "ALTER ROLE nexus_dispatch NOREPLICATION"),
        ):
            _sql(info, unsafe)
            refused("NOLOGIN without elevated attributes")
            _sql(info, undo)
        for unsafe, undo in (
            ("GRANT nexus_dispatch TO nexus_app", "REVOKE nexus_dispatch FROM nexus_app"),
            ("GRANT nexus_app TO nexus_dispatch", "REVOKE nexus_app FROM nexus_dispatch"),
            ("GRANT nexus_retention TO nexus_dispatch",
             "REVOKE nexus_retention FROM nexus_dispatch"),
            ("GRANT nexus_dispatch TO nexus_owner WITH INHERIT TRUE",
             "GRANT nexus_dispatch TO nexus_owner WITH INHERIT FALSE"),
        ):  # fmt: skip
            _sql(info, unsafe)
            refused("unsafe memberships")
            _sql(info, undo)
        _sql(info, "GRANT CREATE ON SCHEMA public TO nexus_dispatch")
        refused("wrong schema grants")
        _sql(info, "REVOKE CREATE ON SCHEMA public FROM nexus_dispatch")

        # The documented procedure: re-run bootstrap.sql (idempotent), then migrate.
        assert "nexus_dispatch" in BOOTSTRAP_SQL.read_text(encoding="utf-8")
        asyncio.run(run_bootstrap(info))
        command.upgrade(cfg, "head")
        assert _version(info) == "0029"

        async def locked_down() -> None:
            conn = await asyncpg.connect(info.dsn("nexus_owner", info.owner_password))
            try:
                await assert_runtime_role_locked_down(conn)
            finally:
                await conn.close()

        asyncio.run(locked_down())
        # The migration leaves the role without CREATE on the schema (it holds it only while
        # the functions change owner).
        assert _sql(info, "SELECT has_schema_privilege('nexus_dispatch', 'public', 'CREATE') "
                          "AS c")[0]["c"] is False  # fmt: skip

        command.downgrade(cfg, "0028")
        assert _version(info) == "0028"
        left = _sql(
            info,
            """
            SELECT (SELECT count(*) FROM pg_class WHERE relname IN
                      ('task_recovery', 'scheduled_jobs', 'scheduled_job_runs')) AS tables,
                   (SELECT count(*) FROM pg_proc WHERE proname LIKE 'nexus_recovery%'
                       OR proname LIKE 'nexus_schedule%' OR proname LIKE 'nexus_dispatch%') AS fns,
                   (SELECT count(*) FROM pg_policies
                     WHERE policyname LIKE '%_dispatch') AS policies,
                   (SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a
                     WHERE a.grantee = 'nexus_dispatch'::regrole) AS table_grants,
                   (SELECT count(*) FROM pg_attribute t, aclexplode(t.attacl) a
                     WHERE a.grantee = 'nexus_dispatch'::regrole) AS column_grants,
                   (SELECT count(*) FROM pg_indexes WHERE indexname LIKE '%_unsettled') AS indexes
        """,
        )[0]
        assert left == {"tables": 0, "fns": 0, "policies": 0, "table_grants": 0,
                        "column_grants": 0, "indexes": 0}  # fmt: skip
        command.upgrade(cfg, "head")
        assert _version(info) == "0029"
        asyncio.run(locked_down())
