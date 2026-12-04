"""Tenant context, pre-auth scoping and RLS helper functions against real PostgreSQL.

All application-side queries run as the restricted ``nexus_app`` role through ``TenantDatabase``.
Setup-only DDL (probe tables + RLS policies) runs as ``nexus_owner``, like a migration would.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from nexus.core.db import create_engine
from nexus.core.tenancy import (
    ActorType,
    PreauthLookup,
    SystemPurpose,
    TenantContext,
    TenantDatabase,
    UnscopedDatabaseAccessError,
    _issue_verified_credential,
    _Scope,
)
from tests.conftest import build_settings
from tests.integration.conftest import PostgresInfo

TENANT_A = uuid.UUID("0190a000-0000-7000-8000-00000000000a")
TENANT_B = uuid.UUID("0190b000-0000-7000-8000-00000000000b")
USER_1 = uuid.UUID("0190c000-0000-7000-8000-000000000001")


@pytest.fixture
async def engine(migrated_postgres: PostgresInfo) -> AsyncIterator[AsyncEngine]:
    # One pooled connection: every transaction reuses the SAME server session, which is exactly
    # the condition under which context leakage would show up.
    eng = create_engine(
        build_settings(
            database_url=migrated_postgres.app_url, database_pool_size=1, database_max_overflow=0
        )
    )
    yield eng
    await eng.dispose()


@pytest.fixture
def db(engine: AsyncEngine) -> TenantDatabase:
    return TenantDatabase(engine)


@pytest.fixture
async def rls_probe_table(migrated_postgres: PostgresInfo) -> AsyncIterator[str]:
    """A tenant table protected exactly like M1 tables will be (ENABLE + FORCE RLS)."""
    pg = migrated_postgres
    owner = await asyncpg.connect(pg.dsn("nexus_owner", pg.owner_password))
    await owner.execute(
        """
        CREATE TABLE _rls_probe (id serial PRIMARY KEY, tenant_id uuid NOT NULL, note text);
        ALTER TABLE _rls_probe ENABLE ROW LEVEL SECURITY;
        ALTER TABLE _rls_probe FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON _rls_probe
            USING (tenant_id = nexus_ctx_tenant())
            WITH CHECK (tenant_id = nexus_ctx_tenant());
        GRANT USAGE ON SEQUENCE _rls_probe_id_seq TO nexus_app;
        """
    )
    # Seed as owner with explicit context (FORCE RLS applies to the owner too).
    for tenant, note in ((TENANT_A, "a-secret"), (TENANT_B, "b-secret")):
        async with owner.transaction():
            await owner.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant))
            await owner.execute(
                "INSERT INTO _rls_probe (tenant_id, note) VALUES ($1, $2)", tenant, note
            )
    try:
        yield "_rls_probe"
    finally:
        await owner.execute("DROP TABLE IF EXISTS _rls_probe")
        await owner.close()


def ctx(tenant: uuid.UUID, user: uuid.UUID | None = USER_1) -> TenantContext:
    return TenantContext(tenant_id=tenant, user_id=user)


async def scalar(session: Any, sql: str, **params: Any) -> Any:
    return (await session.execute(text(sql), params)).scalar()


# ---------------------------------------------------------------------------- context lifecycle


async def test_scoped_session_sets_transaction_local_context(db: TenantDatabase) -> None:
    async with db.scoped(ctx(TENANT_A)) as s:
        assert await scalar(s, "SELECT current_user") == "nexus_app"
        assert await scalar(s, "SELECT nexus_ctx_tenant()") == TENANT_A
        assert await scalar(s, "SELECT nexus_ctx_user()") == USER_1


async def test_task_context_without_user(db: TenantDatabase) -> None:
    task = TenantContext(
        tenant_id=TENANT_A, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_TENANT_DIAGNOSTIC
    )
    async with db.scoped(task) as s:
        assert await scalar(s, "SELECT nexus_ctx_tenant()") == TENANT_A
        assert await scalar(s, "SELECT nexus_ctx_user()") is None


async def _context_seen_by_next_transaction(db: TenantDatabase) -> tuple[Any, Any, int]:
    lookup = PreauthLookup.login_email("probe@example.com")
    async with db.preauth(lookup) as s:
        row = (
            await s.execute(
                text(
                    "SELECT current_setting('app.tenant_id', true), "
                    "current_setting('app.user_id', true), pg_backend_pid()"
                )
            )
        ).one()
    return row[0], row[1], row[2]


async def test_context_cleared_after_commit_on_reused_connection(db: TenantDatabase) -> None:
    async with db.scoped(ctx(TENANT_A)) as s:
        pid_a = await scalar(s, "SELECT pg_backend_pid()")
    tenant, user, pid_next = await _context_seen_by_next_transaction(db)
    assert pid_next == pid_a, "test precondition: same pooled server connection"
    assert (tenant or "") == ""
    assert (user or "") == ""


async def test_context_cleared_after_exception_rollback(db: TenantDatabase) -> None:
    with pytest.raises(RuntimeError, match="boom"):  # noqa: PT012 - raise inside the scope
        async with db.scoped(ctx(TENANT_A)) as s:
            await scalar(s, "SELECT 1")
            raise RuntimeError("boom")
    tenant, user, _ = await _context_seen_by_next_transaction(db)
    assert (tenant or "") == ""
    assert (user or "") == ""


async def test_context_cleared_after_database_error(db: TenantDatabase) -> None:
    with pytest.raises(DBAPIError):
        async with db.scoped(ctx(TENANT_A)) as s:
            await s.execute(text("SELECT 1/0"))
    tenant, _, _ = await _context_seen_by_next_transaction(db)
    assert (tenant or "") == ""


async def test_next_tenant_never_sees_previous_tenant(
    db: TenantDatabase, rls_probe_table: str
) -> None:
    async with db.scoped(ctx(TENANT_A)) as s:
        notes_a = (await s.execute(text("SELECT note FROM _rls_probe"))).scalars().all()
    async with db.scoped(ctx(TENANT_B)) as s:
        notes_b = (await s.execute(text("SELECT note FROM _rls_probe"))).scalars().all()
    assert notes_a == ["a-secret"]
    assert notes_b == ["b-secret"]


async def test_rollback_discards_writes(db: TenantDatabase, rls_probe_table: str) -> None:
    with pytest.raises(RuntimeError):  # noqa: PT012 - write then abort inside the scope
        async with db.scoped(ctx(TENANT_A)) as s:
            await s.execute(
                text("INSERT INTO _rls_probe (tenant_id, note) VALUES (:t, 'temp')"),
                {"t": TENANT_A},
            )
            raise RuntimeError("abort")
    async with db.scoped(ctx(TENANT_A)) as s:
        assert await scalar(s, "SELECT count(*) FROM _rls_probe WHERE note = 'temp'") == 0


# ---------------------------------------------------------------------------- RLS fail-closed


async def test_missing_context_exposes_nothing(db: TenantDatabase, rls_probe_table: str) -> None:
    # A pre-auth scope has no tenant context: the tenant table must look empty...
    async with db.preauth(PreauthLookup.login_email("x@example.com")) as s:
        assert await scalar(s, "SELECT count(*) FROM _rls_probe") == 0


async def test_cross_tenant_write_rejected_by_with_check(
    db: TenantDatabase, rls_probe_table: str
) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        async with db.scoped(ctx(TENANT_A)) as s:
            await s.execute(
                text("INSERT INTO _rls_probe (tenant_id, note) VALUES (:t, 'forged')"),
                {"t": TENANT_B},
            )


async def test_cross_tenant_update_and_delete_affect_nothing(
    db: TenantDatabase, rls_probe_table: str
) -> None:
    async with db.scoped(ctx(TENANT_A)) as s:
        upd = await s.execute(
            text("UPDATE _rls_probe SET note = 'pwned' WHERE tenant_id = :t"), {"t": TENANT_B}
        )
        dele = await s.execute(text("DELETE FROM _rls_probe WHERE tenant_id = :t"), {"t": TENANT_B})
        assert upd.rowcount == 0  # type: ignore[attr-defined]
        assert dele.rowcount == 0  # type: ignore[attr-defined]
    async with db.scoped(ctx(TENANT_B)) as s:
        assert await scalar(s, "SELECT note FROM _rls_probe") == "b-secret"


@pytest.mark.parametrize(
    "malicious_tenant",
    ["", "   ", "not-a-uuid", "' OR 1=1 --", "%", f"{TENANT_B}' OR '1'='1", "0" * 1000],
)
async def test_malformed_tenant_setting_yields_zero_rows(
    db: TenantDatabase, rls_probe_table: str, malicious_tenant: str
) -> None:
    """Even a context forged at the SQL level (bypassing TenantContext validation) fails closed."""
    async with db.scoped(ctx(TENANT_A)) as s:
        await s.execute(
            text("SELECT set_config('app.tenant_id', :v, true)"), {"v": malicious_tenant}
        )
        assert await scalar(s, "SELECT nexus_ctx_tenant()") is None
        assert await scalar(s, "SELECT count(*) FROM _rls_probe") == 0


async def test_runtime_role_cannot_disable_rls(db: TenantDatabase, rls_probe_table: str) -> None:
    with pytest.raises(DBAPIError, match="must be owner"):
        async with db.scoped(ctx(TENANT_A)) as s:
            await s.execute(text("ALTER TABLE _rls_probe DISABLE ROW LEVEL SECURITY"))


# ---------------------------------------------------------------------------- pre-auth scope


async def test_preauth_is_read_only(db: TenantDatabase, rls_probe_table: str) -> None:
    with pytest.raises(DBAPIError, match="read-only transaction"):
        async with db.preauth(PreauthLookup.login_email("x@example.com")) as s:
            await s.execute(
                text("INSERT INTO _rls_probe (tenant_id, note) VALUES (:t, 'x')"), {"t": TENANT_A}
            )
    with pytest.raises(DBAPIError, match="read-only transaction"):
        async with db.preauth(PreauthLookup.login_email("x@example.com")) as s:
            await s.execute(text("CREATE TEMP TABLE t (i int)"))


async def test_preauth_sets_exactly_one_setting(db: TenantDatabase) -> None:
    async with db.preauth(PreauthLookup.login_email("Alice@Example.com")) as s:
        row = (
            await s.execute(
                text(
                    "SELECT nexus_preauth_text('email'), nexus_preauth_text('user_id'), "
                    "nexus_preauth_text('refresh_token_hash'), "
                    "nexus_preauth_text('api_key_prefix'), "
                    "nexus_preauth_text('invitation_token_hash'), nexus_ctx_tenant()"
                )
            )
        ).one()
    assert tuple(row) == ("alice@example.com", None, None, None, None, None)


async def test_preauth_typed_helpers(db: TenantDatabase) -> None:
    user_id = uuid.uuid4()
    async with db.preauth(PreauthLookup.user_memberships(_issue_verified_credential(user_id))) as s:
        assert await scalar(s, "SELECT nexus_preauth_uuid('user_id')") == user_id
    digest = bytes(range(32))
    async with db.preauth(PreauthLookup.refresh_token_hash(digest)) as s:
        assert await scalar(s, "SELECT nexus_preauth_sha256('refresh_token_hash')") == digest


async def test_preauth_inert_inside_authenticated_context(db: TenantDatabase) -> None:
    async with db.scoped(ctx(TENANT_A)) as s:
        await s.execute(text("SELECT set_config('app.preauth_email', 'victim@example.com', true)"))
        assert await scalar(s, "SELECT nexus_preauth_active()") is False
        assert await scalar(s, "SELECT nexus_preauth_text('email')") is None


async def test_preauth_inert_when_tenant_setting_is_malformed(db: TenantDatabase) -> None:
    """A garbage tenant value must not 'look unset' and re-enable pre-auth clauses."""
    async with db.preauth(PreauthLookup.login_email("x@example.com")) as s:
        await s.execute(text("SELECT set_config('app.tenant_id', 'garbage', true)"))
        assert await scalar(s, "SELECT nexus_ctx_tenant()") is None
        assert await scalar(s, "SELECT nexus_preauth_active()") is False
        assert await scalar(s, "SELECT nexus_preauth_text('email')") is None


@pytest.mark.parametrize(
    ("setting", "value", "helper", "expected"),
    [
        ("email", "", "nexus_preauth_text('email')", None),
        ("email", "    ", "nexus_preauth_text('email')", None),
        ("email", "%", "nexus_preauth_text('email')", "%"),  # literal: policies use equality only
        ("email", "' OR 1=1 --", "nexus_preauth_text('email')", "' OR 1=1 --"),
        ("email", "a" * 321, "nexus_preauth_text('email')", None),  # over length cap
        ("user_id", "not-a-uuid", "nexus_preauth_uuid('user_id')", None),
        ("user_id", "%", "nexus_preauth_uuid('user_id')", None),
        ("refresh_token_hash", "ZZ" * 32, "nexus_preauth_sha256('refresh_token_hash')", None),
        ("refresh_token_hash", "ab" * 31, "nexus_preauth_sha256('refresh_token_hash')", None),
        ("refresh_token_hash", "AB" * 32, "nexus_preauth_sha256('refresh_token_hash')", None),
        ("invitation_token_hash", "%", "nexus_preauth_sha256('invitation_token_hash')", None),
    ],
)
async def test_malicious_preauth_values_are_inert(
    db: TenantDatabase, setting: str, value: str, helper: str, expected: Any
) -> None:
    """Raw values set at SQL level (bypassing PreauthLookup validation) never widen access:
    they either normalize to NULL or remain an exact literal for equality matching."""
    async with db.preauth(PreauthLookup.login_email("x@example.com")) as s:
        await s.execute(
            text("SELECT set_config(:n, :v, true)"), {"n": f"app.preauth_{setting}", "v": value}
        )
        assert await scalar(s, f"SELECT {helper}") == expected  # helper is a fixed literal


# ---------------------------------------------------------------------------- runtime guard


async def test_raw_engine_access_is_blocked(db: TenantDatabase, engine: AsyncEngine) -> None:
    with pytest.raises(UnscopedDatabaseAccessError):
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))


async def test_raw_session_factory_is_blocked(db: TenantDatabase, engine: AsyncEngine) -> None:
    rogue = async_sessionmaker(engine)
    with pytest.raises(UnscopedDatabaseAccessError):
        async with rogue() as session:
            await session.execute(text("SELECT 1"))


async def test_scope_marker_does_not_survive_checkin(
    db: TenantDatabase, engine: AsyncEngine
) -> None:
    async with db.scoped(ctx(TENANT_A)) as s:
        await scalar(s, "SELECT 1")
    # Same (single) pooled connection, now checked out without a scope: must be blocked.
    with pytest.raises(UnscopedDatabaseAccessError):
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))


async def test_probe_scope_allows_only_select_1(db: TenantDatabase) -> None:
    await db.probe()
    with pytest.raises(UnscopedDatabaseAccessError, match="only allows SELECT 1"):
        async with db._transaction(_Scope.PROBE) as s:
            await s.execute(text("SELECT current_setting('app.tenant_id', true)"))


async def test_scoped_rejects_untyped_context(db: TenantDatabase) -> None:
    with pytest.raises(TypeError):
        async with db.scoped({"tenant_id": str(TENANT_A)}):  # type: ignore[arg-type]
            pass
    with pytest.raises(TypeError):
        async with db.preauth("app.preauth_email"):  # type: ignore[arg-type]
            pass
