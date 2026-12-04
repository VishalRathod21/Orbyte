"""M2 step 1: privilege and trigger-abuse matrix for migration 0011 (S-1 to S-27).

PENDING, not implemented here: S-21 (gateway:configure routes reject API keys) is pending for
step 7 (gateway API routes) and S-22 (provider-key hygiene) is pending for step 9 (provider adapter
and key handling). Everything database-level is here.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import pytest

from tests.integration.conftest import BOOTSTRAP_SQL, PostgresInfo
from tests.integration.gateway_support import (
    GatewayEnv,
    add_budget,
    admit,
    app_connection,
    as_role,
    expire_attempt,
    new_id,
    owner_connection,
    set_ctx,
    superuser,
    tenant_key,
)
from tests.integration.security_catalog import (
    APP,
    DEFINER_FUNCTIONS,
    LEDGER,
    RECON,
    assert_definer_allowlist,
)

M2_TABLES = (
    "catalog_versions", "catalog_deployments", "catalog_active", "platform_budget_versions",
    "platform_budget_active", "budgets", "budget_counters", "llm_attempts",
    "llm_attempt_outcomes", "llm_attempt_due",
)  # fmt: skip
CONFIG_TABLES = M2_TABLES[:5]


async def _rejected(conn: asyncpg.Connection, sql: str, *args: object, state: str = "42501") -> str:
    with pytest.raises(asyncpg.PostgresError) as info:
        async with conn.transaction():
            await conn.execute(sql, *args)
    assert info.value.sqlstate == state, (sql, info.value.sqlstate, str(info.value))
    return str(info.value)


@pytest.fixture
async def recon_login(migrated_postgres: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    """A real nexus_recon login: re-run the bootstrap with a recon password (idempotent)."""
    pg, password = migrated_postgres, secrets.token_urlsafe(16)
    conn = await asyncpg.connect(
        pg.superuser_dsn,
        server_settings={"nexus.owner_password": pg.owner_password,
                         "nexus.app_password": pg.app_password,
                         "nexus.recon_password": password},
    )  # fmt: skip
    try:
        await conn.execute(BOOTSTRAP_SQL.read_text(encoding="utf-8"))
    finally:
        await conn.close()
    recon = await asyncpg.connect(pg.dsn(RECON, password))
    try:
        assert await recon.fetchval("SELECT current_user") == RECON
        yield recon
    finally:
        await recon.close()


# ------------------------------------------------------------------- S-1, S-16, S-17: no writes


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO budget_counters (counter_key, scope_kind, period, window_id, lock_rank) "
        "VALUES ('p:d:2099-01-01', 'platform', 'day', 'd:2099-01-01', 4)",
        "UPDATE budget_counters SET total_units = 0",
        "DELETE FROM budget_counters",
        "TRUNCATE budget_counters",
    ],
)
async def test_s1_runtime_roles_cannot_write_counters(
    gw: GatewayEnv, recon_login: asyncpg.Connection, sql: str
) -> None:
    async with app_connection(gw.pg) as app:
        message = await _rejected(app, sql)
        assert "permission denied" in message  # privilege, not RLS
    message = await _rejected(recon_login, sql)
    assert "permission denied" in message


async def test_s16_ledger_rows_are_not_updatable_or_deletable(
    gw: GatewayEnv, recon_login: asyncpg.Connection
) -> None:
    org = await gw.org("s16")
    async with app_connection(gw.pg) as app:
        row = await admit(app, org)
        aid = row["attempt_id"]
        for sql in ("UPDATE llm_attempts SET reserved_units = 0 WHERE attempt_id = $1",
                    "DELETE FROM llm_attempts WHERE attempt_id = $1",
                    "UPDATE llm_attempt_due SET resolved_at = now() WHERE attempt_id = $1",
                    "DELETE FROM llm_attempt_due WHERE attempt_id = $1",
                    "DELETE FROM llm_attempt_outcomes WHERE attempt_id = $1"):  # fmt: skip
            await _rejected(app, sql, aid)
    # The reconciler may lease due rows (only those columns) and nothing else.
    async with recon_login.transaction():
        await recon_login.execute(
            "UPDATE llm_attempt_due SET claimed_until = now() + interval '5 minutes', "
            "claim_count = claim_count + 1 WHERE attempt_id = $1", aid)  # fmt: skip
    await _rejected(
        recon_login, "UPDATE llm_attempt_due SET resolved_at = now() WHERE attempt_id = $1", aid
    )
    await _rejected(recon_login, "UPDATE llm_attempts SET expires_at = now() WHERE attempt_id = $1",
                    aid)  # fmt: skip


@pytest.mark.parametrize("table", CONFIG_TABLES)
async def test_s17_config_is_loaded_only_by_the_migration_role(
    gw: GatewayEnv, recon_login: asyncpg.Connection, table: str
) -> None:
    async with app_connection(gw.pg) as app:
        await _rejected(app, f"DELETE FROM {table}")
        await _rejected(app, f"UPDATE {table} SET version_id = version_id")
    await _rejected(recon_login, f"SELECT * FROM {table}")


_VERSION_WRITES = (
    "UPDATE catalog_versions SET loaded_by = 'x'",
    "DELETE FROM catalog_deployments",
    "UPDATE platform_budget_versions SET daily_limit_units = 1",
)


async def test_s17_versions_are_immutable_even_for_the_owner(gw: GatewayEnv) -> None:
    async with owner_connection(gw.pg) as owner:
        # Layer 1: the owner has no UPDATE/DELETE policy, so RLS filters every row out.
        for sql in _VERSION_WRITES:
            async with owner.transaction():
                assert (await owner.execute(sql)).endswith(" 0"), sql
        # TRUNCATE is not governed by RLS: the immutability trigger refuses it.
        assert "append-only" in await _rejected(owner, "TRUNCATE catalog_versions CASCADE")
    # Layer 2: even a role that bypasses RLS (superuser) is refused by the trigger.
    async with superuser(gw.pg) as su:
        for sql in _VERSION_WRITES:
            assert "append-only" in await _rejected(su, sql)


# --------------------------------------------------------------------- S-2, S-27: exact ACLs

_ACL_SQL = """
SELECT c.relname AS tbl, '*' AS col, a.privilege_type AS priv,
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(c.relacl) a
 WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
UNION ALL
SELECT c.relname, att.attname, a.privilege_type,
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END
  FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(att.attacl) a
 WHERE n.nspname = 'public' AND c.relname = ANY($1::text[]) AND att.attnum > 0
"""


def _cols(table: str, priv: str, role: str, columns: str) -> set[tuple[str, str, str, str]]:
    return {(table, col.strip(), priv, role) for col in columns.split(",")}


EXPECTED_M2_ACL: set[tuple[str, str, str, str]] = {
    *{(t, "*", "SELECT", r) for t in CONFIG_TABLES for r in (APP, LEDGER)},
    *{("budgets", "*", "SELECT", r) for r in (APP, LEDGER)},
    *{("budget_counters", "*", "SELECT", r) for r in (APP, RECON, LEDGER)},
    *{("llm_attempts", "*", "SELECT", r) for r in (APP, LEDGER)},
    *{("llm_attempt_outcomes", "*", "SELECT", r) for r in (APP, LEDGER)},
    *{("llm_attempt_due", "*", "SELECT", r) for r in (RECON, LEDGER)},
    *_cols("budgets", "INSERT", APP, "id, tenant_id, scope_kind, api_key_id, period, "
           "limit_units, enabled, created_by, updated_by"),
    *_cols("budgets", "UPDATE", APP, "limit_units, enabled, updated_by"),
    *_cols("budget_counters", "INSERT", LEDGER, "counter_key, scope_kind, tenant_id, api_key_id, "
           "budget_id, period, window_id, lock_rank, limit_units"),
    *_cols("budget_counters", "UPDATE", LEDGER,
           "limit_units, total_units, frozen, frozen_at, updated_at"),
    *_cols("llm_attempts", "INSERT", APP, "attempt_id, tenant_id, request_id, attempt_no, "
           "actor_type, user_id, api_key_id, deployment_id, max_tokens_requested, stream"),
    *_cols("llm_attempts", "SELECT", RECON, "attempt_id, tenant_id, reserved_units, "
           "counter_keys, windows, expires_at, created_at"),
    *_cols("llm_attempts", "UPDATE", LEDGER, "expires_at"),
    *_cols("llm_attempt_outcomes", "INSERT", APP, "attempt_id, tenant_id, kind, status, "
           "error_class, usage_source, input_tokens, cached_input_tokens, output_tokens, "
           "provider_request_id"),
    *_cols("llm_attempt_outcomes", "INSERT", RECON,
           "attempt_id, tenant_id, kind, status, usage_source"),
    *_cols("llm_attempt_outcomes", "SELECT", RECON, "attempt_id, tenant_id, cost_units"),
    *_cols("llm_attempt_due", "UPDATE", RECON, "claimed_until, claim_count, stuck_at"),
    *_cols("llm_attempt_due", "INSERT", LEDGER, "attempt_id, tenant_id, due_at"),
    *_cols("llm_attempt_due", "UPDATE", LEDGER, "resolved_at"),
}  # fmt: skip
EXPECTED_M1_TABLE_ADDITIONS: set[tuple[str, str, str, str]] = {
    *_cols("audit_log", "INSERT", RECON, "id, tenant_id, actor_type, action, resource_type, "
           "resource_id, outcome, details"),
    *_cols("audit_log", "SELECT", RECON,
           "tenant_id, action, resource_type, resource_id, created_at, details"),
    *_cols("audit_log", "INSERT", LEDGER, "id, tenant_id, actor_type, actor_id, action, "
           "resource_type, resource_id, outcome, details"),
    *_cols("tenants", "SELECT", RECON, "id, status"),
}  # fmt: skip


async def test_s2_table_and_column_acls_are_exact(owner_conn: asyncpg.Connection) -> None:
    rows = await owner_conn.fetch(_ACL_SQL, list(M2_TABLES))
    actual = {tuple(r) for r in rows if r["grantee"] != "nexus_owner"}
    assert actual == EXPECTED_M2_ACL
    m1 = await owner_conn.fetch(_ACL_SQL, ["audit_log", "tenants"])
    added = {tuple(r) for r in m1 if r["grantee"] in (RECON, LEDGER, "PUBLIC")}
    assert added == EXPECTED_M1_TABLE_ADDITIONS


async def test_s3_s4_s27_definer_allowlist_and_function_acls(
    owner_conn: asyncpg.Connection,
) -> None:
    await assert_definer_allowlist(owner_conn)
    invokers = {
        "nexus_budget_mutation_lock()": set(),
        "nexus_budget_validate()": set(),
        "nexus_config_activation_lock()": set(),
        "nexus_immutable_row()": set(),
        "nexus_gateway_audit_scope_ok(uuid,text,text)": {RECON, LEDGER},
    }
    for sig, allowed in invokers.items():
        info = await owner_conn.fetchrow(
            "SELECT p.oid, p.prosecdef, pg_get_userbyid(p.proowner) AS owner, p.proconfig "
            "FROM pg_proc p WHERE p.oid = $1::regprocedure", f"public.{sig}")  # fmt: skip
        assert info["prosecdef"] is False, sig
        assert info["owner"] == "nexus_owner", sig
        assert list(info["proconfig"]) == ["search_path=pg_catalog, public, pg_temp"], sig
        for role in ("public", APP, RECON, LEDGER):
            can = await owner_conn.fetchval(
                "SELECT has_function_privilege($1, $2::oid, 'EXECUTE')", role, info["oid"]
            )
            assert can == (role in allowed), (sig, role)
    assert set(DEFINER_FUNCTIONS) == {
        "nexus_llm_admit()", "nexus_llm_due_enqueue()", "nexus_llm_settle()",
        "nexus_llm_settle_after()", "nexus_budget_counter_sync()", "nexus_platform_limits_sync()",
        "nexus_freeze_counter(text)", "nexus_unfreeze_counter(text,uuid)",
    }  # fmt: skip


# ----------------------------------------------------------------- S-5 to S-7, S-25: role escapes


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TEMP TABLE escape (id int)",
        "CREATE FUNCTION pg_temp.f() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "CREATE TABLE public.escape (id int)",
        "SET ROLE nexus_ledger",
        "SET ROLE nexus_owner",
        "SET ROLE nexus_app",
        "SET session_replication_role = replica",
        "ALTER TABLE budget_counters DISABLE TRIGGER USER",
        "ALTER TABLE llm_attempts NO FORCE ROW LEVEL SECURITY",
    ],
)
async def test_s5_s6_s7_recon_login_cannot_escape(
    recon_login: asyncpg.Connection, sql: str
) -> None:
    await _rejected(recon_login, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE FUNCTION pg_temp.f() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "SET ROLE nexus_ledger",
        "SET ROLE nexus_recon",
        "ALTER TABLE budget_counters DISABLE TRIGGER USER",
    ],
)
async def test_s5_s6_s7_app_cannot_escape(gw: GatewayEnv, sql: str) -> None:
    async with app_connection(gw.pg) as app:
        await _rejected(app, sql)


async def test_s6_s25_recon_and_ledger_role_attributes(owner_conn: asyncpg.Connection) -> None:
    assert await owner_conn.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", RECON)
    assert not await owner_conn.fetchval(
        "SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", LEDGER
    )
    for role in (LEDGER, RECON):
        for obj, priv in (("public", "CREATE"),):
            assert not await owner_conn.fetchval("SELECT has_schema_privilege($1, $2, $3)",
                                                 role, obj, priv)  # fmt: skip
        assert not await owner_conn.fetchval(
            "SELECT has_database_privilege($1, current_database(), 'CREATE')", role
        )
    assert (
        await owner_conn.fetchval(
            "SELECT count(*) FROM pg_auth_members WHERE member = ANY (ARRAY["
            "'nexus_app'::regrole, 'nexus_recon'::regrole, 'nexus_ledger'::regrole])"
        )
        == 0
    )


# --------------------------------------------- S-25: nexus_recon bootstrap and credential gating

_RECON_ROW = (
    "SELECT a.rolcanlogin, a.rolsuper, a.rolinherit, a.rolcreaterole, a.rolcreatedb, "
    "a.rolreplication, a.rolbypassrls, a.rolconnlimit, a.rolvaliduntil, a.rolpassword, r.rolconfig "
    "FROM pg_authid a JOIN pg_roles r ON r.oid = a.oid WHERE a.rolname = 'nexus_recon'"
)
_RECON_ATTRS = {
    "rolcanlogin": True, "rolsuper": False, "rolinherit": False, "rolcreaterole": False,
    "rolcreatedb": False, "rolreplication": False, "rolbypassrls": False, "rolconnlimit": -1,
    "rolvaliduntil": None,
    "rolconfig": ["statement_timeout=30s", "idle_in_transaction_session_timeout=60s"],
}  # fmt: skip


@asynccontextmanager
async def _bootstrap_session(
    pg: PostgresInfo, recon_password: str | None
) -> AsyncIterator[asyncpg.Connection]:
    """A superuser session with the bootstrap settings, inside a transaction that is rolled back."""
    settings = {"nexus.owner_password": pg.owner_password, "nexus.app_password": pg.app_password}
    if recon_password is not None:
        settings["nexus.recon_password"] = recon_password
    conn = await asyncpg.connect(pg.superuser_dsn, server_settings=settings)
    tx = conn.transaction()
    await tx.start()
    try:
        yield conn
    finally:
        await tx.rollback()
        await conn.close()


async def _bootstrap(conn: asyncpg.Connection) -> None:
    await conn.execute(BOOTSTRAP_SQL.read_text(encoding="utf-8"))


async def _recon_row(conn: asyncpg.Connection) -> dict[str, object]:
    row = await conn.fetchrow(_RECON_ROW)
    assert row is not None
    return dict(row)


def _without_password(row: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in row.items() if k != "rolpassword"}


@pytest.mark.parametrize("configured", [False, True])
async def test_s25_new_recon_role_is_always_login(
    migrated_postgres: PostgresInfo, configured: bool
) -> None:
    """A brand-new nexus_recon is LOGIN whether or not a password is configured (rolled back)."""
    password = secrets.token_urlsafe(16) if configured else None
    async with _bootstrap_session(migrated_postgres, password) as su:
        await su.execute("ALTER ROLE nexus_recon RENAME TO nexus_recon_displaced")
        await _bootstrap(su)
        row = await _recon_row(su)
        assert _without_password(row) == _RECON_ATTRS
        if configured:
            assert str(row["rolpassword"]).startswith("SCRAM-SHA-256$")
        else:
            assert row["rolpassword"] is None  # no blank, default or invented password


async def test_s25_existing_nologin_recon_role_is_corrected_to_login(
    migrated_postgres: PostgresInfo,
) -> None:
    async with _bootstrap_session(migrated_postgres, None) as su:
        await su.execute("ALTER ROLE nexus_recon NOLOGIN PASSWORD NULL")
        await _bootstrap(su)
        row = await _recon_row(su)
        assert _without_password(row) == _RECON_ATTRS
        assert row["rolpassword"] is None


async def test_s25_missing_password_config_changes_nothing(migrated_postgres: PostgresInfo) -> None:
    """Re-running without nexus.recon_password (unset or empty) keeps every attribute, including
    an explicitly provisioned password and the absence of one."""
    async with _bootstrap_session(migrated_postgres, None) as su:
        for provisioned in (secrets.token_urlsafe(16), None):
            if provisioned is None:
                await su.execute("ALTER ROLE nexus_recon PASSWORD NULL")
            else:
                await su.execute(f"ALTER ROLE nexus_recon PASSWORD '{provisioned}'")
            before = await _recon_row(su)
            assert _without_password(before) == _RECON_ATTRS
            await _bootstrap(su)  # setting never defined: current_setting() is NULL
            assert await _recon_row(su) == before
            await su.execute("SET LOCAL nexus.recon_password = ''")
            await _bootstrap(su)  # defined but empty
            assert await _recon_row(su) == before


@pytest.mark.parametrize("weak", ["short-password", "               x"])
async def test_s25_weak_recon_password_is_refused(
    migrated_postgres: PostgresInfo, weak: str
) -> None:
    async with _bootstrap_session(migrated_postgres, weak) as su:
        before = await _recon_row(su)
        with pytest.raises(asyncpg.RaiseError, match="at least 16 characters"):
            async with su.transaction():  # savepoint, so the outer rollback still works
                await _bootstrap(su)
        assert await _recon_row(su) == before


async def test_s25_reconciler_cannot_connect_without_provisioned_credentials(
    migrated_postgres: PostgresInfo,
) -> None:
    """With no provisioned password, nexus_recon cannot authenticate with any credential."""
    pg = migrated_postgres
    async with superuser(pg) as su:
        await su.execute("ALTER ROLE nexus_recon PASSWORD NULL")  # the unprovisioned state
    for attempt in ("", secrets.token_urlsafe(16)):
        with pytest.raises(asyncpg.InvalidAuthorizationSpecificationError):
            await asyncpg.connect(pg.dsn(RECON, attempt))
    # Only once a password is provisioned explicitly (here through the bootstrap, the recon_login
    # fixture path) can the role connect, and then only with that password.
    password = secrets.token_urlsafe(16)
    conn = await asyncpg.connect(
        pg.superuser_dsn,
        server_settings={"nexus.owner_password": pg.owner_password,
                         "nexus.app_password": pg.app_password,
                         "nexus.recon_password": password},
    )  # fmt: skip
    try:
        await _bootstrap(conn)
    finally:
        await conn.close()
    recon = await asyncpg.connect(pg.dsn(RECON, password))
    try:
        assert await recon.fetchval("SELECT current_user") == RECON
    finally:
        await recon.close()
    with pytest.raises(asyncpg.InvalidAuthorizationSpecificationError):
        await asyncpg.connect(pg.dsn(RECON, secrets.token_urlsafe(16)))


async def test_s25_recon_has_no_unintended_privileges(migrated_postgres: PostgresInfo) -> None:
    async with superuser(migrated_postgres) as su:
        row = await _recon_row(su)
        assert _without_password(row) == _RECON_ATTRS
        owned = await su.fetchval(
            "SELECT (SELECT count(*) FROM pg_class WHERE relowner = r.oid) "
            "+ (SELECT count(*) FROM pg_proc WHERE proowner = r.oid) "
            "+ (SELECT count(*) FROM pg_namespace WHERE nspowner = r.oid) "
            "+ (SELECT count(*) FROM pg_type WHERE typowner = r.oid) "
            "+ (SELECT count(*) FROM pg_database WHERE datdba = r.oid) "
            "FROM pg_roles r WHERE r.rolname = 'nexus_recon'"
        )
        assert owned == 0
        assert (
            await su.fetchval(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r "
                "ON r.oid IN (m.member, m.roleid) WHERE r.rolname = 'nexus_recon'"
            )
            == 0
        )
        assert (
            await su.fetchval(
                "SELECT count(*) FROM pg_default_acl d, pg_roles r "
                "WHERE r.rolname = 'nexus_recon' AND (d.defaclrole = r.oid "
                "OR d.defaclacl::text LIKE '%nexus_recon=%')"
            )
            == 0
        )
        privs = {
            p: await su.fetchval(
                "SELECT has_database_privilege('nexus_recon', current_database(), $1)", p
            )
            for p in ("CONNECT", "CREATE", "TEMPORARY")
        }
        assert privs == {"CONNECT": True, "CREATE": False, "TEMPORARY": False}
        assert await su.fetchval("SELECT has_schema_privilege('nexus_recon', 'public', 'USAGE')")
        assert not await su.fetchval(
            "SELECT has_schema_privilege('nexus_recon', 'public', 'CREATE')"
        )


# ------------------------------------------------------------------------ S-8 to S-10: triggers


@pytest.mark.parametrize("fn", ["nexus_llm_admit", "nexus_llm_settle", "nexus_budget_counter_sync"])
async def test_s8_trigger_functions_cannot_be_called_directly(gw: GatewayEnv, fn: str) -> None:
    async with app_connection(gw.pg) as app:
        await _rejected(app, f"SELECT public.{fn}()")  # no EXECUTE at all
    async with superuser(gw.pg) as su:
        with pytest.raises(asyncpg.PostgresError, match="only be called as triggers"):
            await su.execute(f"SELECT public.{fn}()")


async def test_s9_ledger_functions_refuse_foreign_trigger_contexts(gw: GatewayEnv) -> None:
    # The migration role can't even attach them (no EXECUTE).
    async with owner_connection(gw.pg) as owner:
        await _rejected(owner, "CREATE TEMP TABLE scratch (tenant_id uuid); CREATE TRIGGER t "
                        "BEFORE INSERT ON scratch FOR EACH ROW EXECUTE FUNCTION "
                        "public.nexus_llm_admit()")  # fmt: skip
    # A superuser can; the function's own context check still refuses to run.
    async with superuser(gw.pg) as su:

        async def fire_in_scratch_table() -> None:
            async with su.transaction():
                await su.execute("CREATE TEMP TABLE scratch (attempt_id uuid, tenant_id uuid)")
                for fn in ("nexus_llm_admit", "nexus_llm_settle"):
                    await su.execute(f"CREATE TRIGGER t_{fn} BEFORE INSERT ON scratch FOR EACH "
                                     f"ROW EXECUTE FUNCTION public.{fn}()")  # fmt: skip
                await su.execute("INSERT INTO scratch VALUES (gen_random_uuid(), "
                                 "gen_random_uuid())")  # fmt: skip

        with pytest.raises(asyncpg.PostgresError, match="invalid trigger context"):
            await fire_in_scratch_table()


async def test_s10_single_admission_trigger_and_no_trigger_depth(
    owner_conn: asyncpg.Connection,
) -> None:
    rows = await owner_conn.fetch(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'public.llm_attempts'::regclass "
        "AND NOT tgisinternal AND (tgtype & 2) = 2 AND (tgtype & 4) = 4"
    )  # BEFORE + INSERT
    assert [r["tgname"] for r in rows] == ["trg_llm_attempts_admit"]
    assert (
        await owner_conn.fetchval(
            "SELECT count(*) FROM pg_policies WHERE qual ILIKE '%trigger_depth%' "
            "OR with_check ILIKE '%trigger_depth%'"
        )
        == 0
    )


# --------------------------------------------------------- S-11 to S-15: admission/settlement abuse


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("reserved_units", "0"),
        ("counter_keys", "'{}'"),
        ("catalog_version", "'x'"),
        ("expires_at", "now()"),
        ("max_tokens_effective", "1"),
    ],
)
async def test_s11_trigger_set_columns_are_not_insertable(
    gw: GatewayEnv, column: str, value: str
) -> None:
    org = await gw.org("s11")
    async with app_connection(gw.pg) as app, app.transaction():
        await set_ctx(app, org.tenant_id, org.owner_id)
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
            await app.execute(
                f"INSERT INTO llm_attempts (attempt_id, tenant_id, request_id, attempt_no, "
                f"actor_type, user_id, deployment_id, max_tokens_requested, stream, {column}) "
                f"VALUES ($1, $2, 'r', 1, 'user', $3, 'dep-a', 10, false, {value})",
                new_id(), org.tenant_id, org.owner_id)  # fmt: skip


async def test_s12_foreign_tenant_attempt_is_refused_before_any_lock(gw: GatewayEnv) -> None:
    a, b = await gw.org("s12a"), await gw.org("s12b")
    async with app_connection(gw.pg) as app, superuser(gw.pg) as su:
        await add_budget(app, b, limit=10**9)
        victim = tenant_key(await admit(app, b))
        pid = app.get_server_pid()
        tr = app.transaction()
        await tr.start()
        try:
            await set_ctx(app, a.tenant_id, a.owner_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError) as info:
                await app.execute(
                    "INSERT INTO llm_attempts (attempt_id, tenant_id, request_id, attempt_no, "
                    "actor_type, user_id, deployment_id, max_tokens_requested, stream) "
                    "VALUES ($1, $2, 'r', 1, 'user', $3, 'dep-a', 10, false)",
                    new_id(), b.tenant_id, a.owner_id)  # fmt: skip
            assert "tenant context" in str(info.value)
            assert "units" not in str(info.value)
            assert info.value.detail is None
            # Still inside the failed transaction: no advisory lock, victim counter not locked.
            assert await su.fetch("SELECT 1 FROM pg_locks WHERE pid = $1 AND locktype = 'advisory'",
                                  pid) == []  # fmt: skip
            async with su.transaction():
                assert (
                    await su.fetchval(
                        "SELECT 1 FROM budget_counters WHERE counter_key = $1 FOR UPDATE NOWAIT",
                        victim,
                    )
                    == 1
                )
        finally:
            await tr.rollback()


async def test_s13_outcome_role_rules(gw: GatewayEnv) -> None:
    org = await gw.org("s13")
    async with app_connection(gw.pg) as app, as_role(gw.pg, RECON) as recon, \
            superuser(gw.pg) as su:  # fmt: skip
        row = await admit(app, org)
        await expire_attempt(su, row["attempt_id"])
        async with app.transaction():
            await set_ctx(app, org.tenant_id, org.owner_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await app.execute(
                    "INSERT INTO llm_attempt_outcomes (attempt_id, tenant_id, kind, status, "
                    "usage_source) VALUES ($1, $2, 'expired_unresolved', 'expired', "
                    "'reserved_maximum')", row["attempt_id"], org.tenant_id)  # fmt: skip
        live = await admit(app, org)  # not expired: only the role rule can refuse it
        async with recon.transaction():
            await set_ctx(recon, org.tenant_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await recon.execute(
                    "INSERT INTO llm_attempt_outcomes (attempt_id, tenant_id, kind, status, "
                    "usage_source) VALUES ($1, $2, 'provider_result', 'ok', 'reserved_maximum')",
                    live["attempt_id"], org.tenant_id)  # fmt: skip


async def test_s14_outcome_cost_is_never_supplied_and_tokens_are_checked(gw: GatewayEnv) -> None:
    org = await gw.org("s14")
    async with app_connection(gw.pg) as app:
        row = await admit(app, org)
        async with app.transaction():
            await set_ctx(app, org.tenant_id, org.owner_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                await app.execute(
                    "INSERT INTO llm_attempt_outcomes (attempt_id, tenant_id, kind, status, "
                    "usage_source, input_tokens, cached_input_tokens, output_tokens, cost_units) "
                    "VALUES ($1, $2, 'provider_result', 'ok', 'provider_reported', 1, 0, 1, 0)",
                    row["attempt_id"], org.tenant_id)  # fmt: skip
        async with app.transaction():
            await set_ctx(app, org.tenant_id, org.owner_id)
            with pytest.raises(asyncpg.CheckViolationError):
                await app.execute(
                    "INSERT INTO llm_attempt_outcomes (attempt_id, tenant_id, kind, status, "
                    "usage_source, input_tokens, cached_input_tokens, output_tokens) "
                    "VALUES ($1, $2, 'provider_result', 'ok', 'provider_reported', -1, 0, 1)",
                    row["attempt_id"], org.tenant_id)  # fmt: skip


# ------------------------------------------------------- S-18 to S-20, S-23, S-26: budgets, ledger


async def test_s18_budget_mutation_serializes_admission_for_that_tenant(gw: GatewayEnv) -> None:
    a, b = await gw.org("s18a"), await gw.org("s18b")
    async with app_connection(gw.pg) as mutator, app_connection(gw.pg) as admitter:
        budget_a = await add_budget(mutator, a, limit=10**9)
        budget_b = await add_budget(mutator, b, limit=10**9)
        tr = mutator.transaction()
        await tr.start()
        try:
            await set_ctx(mutator, a.tenant_id, a.owner_id)
            assert await mutator.execute("UPDATE budgets SET limit_units = 10 WHERE id = $1",
                                         budget_a) == "UPDATE 1"  # fmt: skip
            # Another tenant's budget is invisible to this context.
            assert await mutator.execute("UPDATE budgets SET limit_units = 10 WHERE id = $1",
                                         budget_b) == "UPDATE 0"  # fmt: skip

            # Admission for tenant A waits on T(A) exclusive; tenant B is unaffected.
            async def admit_tenant_a_with_short_lock_timeout() -> None:
                async with admitter.transaction():
                    await admitter.execute("SET LOCAL lock_timeout = '300ms'")
                    await set_ctx(admitter, a.tenant_id, a.owner_id)
                    await admitter.execute(
                        "INSERT INTO llm_attempts (attempt_id, tenant_id, request_id, attempt_no, "
                        "actor_type, user_id, deployment_id, max_tokens_requested, stream) "
                        "VALUES ($1, $2, 'r', 1, 'user', $3, 'dep-a', 10, false)",
                        new_id(), a.tenant_id, a.owner_id)  # fmt: skip

            with pytest.raises(asyncpg.LockNotAvailableError):
                await admit_tenant_a_with_short_lock_timeout()
            await admit(admitter, b)
        finally:
            await tr.rollback()


async def test_s19_budgets_are_tighten_only(gw: GatewayEnv) -> None:
    org = await gw.org("s19")
    async with app_connection(gw.pg) as app:
        with pytest.raises(asyncpg.CheckViolationError):
            await add_budget(app, org, limit=10**16 + 1)  # above the monthly platform ceiling
        await add_budget(app, org, limit=500)
        with pytest.raises(asyncpg.CheckViolationError):
            await add_budget(app, org, limit=501, api_key=True)


async def test_s20_unfreeze_is_migration_role_only(
    gw: GatewayEnv, recon_login: asyncpg.Connection
) -> None:
    async with app_connection(gw.pg) as app:
        await _rejected(app, "SELECT nexus_unfreeze_counter('x', gen_random_uuid())")
    await _rejected(recon_login, "SELECT nexus_unfreeze_counter('x', gen_random_uuid())")
    async with app_connection(gw.pg) as app:
        await _rejected(app, "SELECT nexus_freeze_counter('x')")


async def test_s23_denial_reveals_only_scope_and_period(gw: GatewayEnv) -> None:
    org = await gw.org("s23")
    async with app_connection(gw.pg) as app:
        await add_budget(app, org, limit=100, api_key=True)
        with pytest.raises(asyncpg.PostgresError) as info:
            await admit(app, org, as_key=True)
    assert info.value.sqlstate == "NXB01"
    assert str(info.value).splitlines()[0] == "budget_exceeded"
    assert info.value.detail == "scope=api_key period=month"


async def test_s26_ledger_cannot_really_update_intents(gw: GatewayEnv) -> None:
    org = await gw.org("s26")
    async with app_connection(gw.pg) as app:
        row = await admit(app, org)
    async with as_role(gw.pg, LEDGER) as ledger:
        await _rejected(ledger, "UPDATE llm_attempts SET expires_at = now() WHERE attempt_id = $1",
                        row["attempt_id"])  # fmt: skip
    # Even with the immutability trigger disabled (superuser-only switch), RLS still refuses.
    async with superuser(gw.pg) as su:
        await su.execute("SET session_replication_role = replica")
        await su.execute(f"SET ROLE {LEDGER}")
        message = await _rejected(
            su, "UPDATE llm_attempts SET expires_at = now() WHERE attempt_id = $1",
            row["attempt_id"])  # fmt: skip
        assert "row-level security" in message
    async with superuser(gw.pg) as su:
        assert await su.fetchval("SELECT expires_at FROM llm_attempts WHERE attempt_id = $1",
                                 row["attempt_id"]) == row["expires_at"]  # fmt: skip


async def test_counters_are_visible_only_to_their_tenant(gw: GatewayEnv) -> None:
    a, b = await gw.org("vis-a"), await gw.org("vis-b")
    async with app_connection(gw.pg) as app:
        await add_budget(app, a, limit=10**9)
        await admit(app, a)
        async with app.transaction():
            await set_ctx(app, b.tenant_id, b.owner_id)
            rows = await app.fetch("SELECT counter_key, scope_kind, tenant_id FROM budget_counters")
    assert all(r["tenant_id"] == b.tenant_id and r["scope_kind"] != "platform" for r in rows)
