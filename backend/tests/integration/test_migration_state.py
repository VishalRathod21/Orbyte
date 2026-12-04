"""Migration state (alembic_version) is writable only by the migration role (migration 0004).

The runtime role is exercised over a raw asyncpg connection (no application guard in between), so
these tests prove enforcement at the database level.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.integration.conftest import PostgresInfo, alembic_config, run_bootstrap

ALL_TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@pytest.fixture
async def app_conn(migrated_postgres: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.dsn("nexus_app", pg.app_password))
    try:
        yield conn
    finally:
        await conn.close()


async def _app_privileges(owner_conn: asyncpg.Connection) -> dict[str, bool]:
    return {
        privilege: await owner_conn.fetchval(
            "SELECT has_table_privilege('nexus_app', 'public.alembic_version', $1)", privilege
        )
        for privilege in ALL_TABLE_PRIVILEGES
    }


async def _alembic(fn: Callable[[Config, str], None], cfg: Config, revision: str) -> None:
    """Alembic's env.py calls asyncio.run(), so drive it from a worker thread in async tests."""
    await asyncio.to_thread(fn, cfg, revision)


def _head(pg: PostgresInfo) -> str:
    head = ScriptDirectory.from_config(alembic_config(pg.owner_url)).get_current_head()
    assert head is not None
    return head


async def test_app_role_has_no_privileges_on_migration_state(
    owner_conn: asyncpg.Connection,
) -> None:
    assert await _app_privileges(owner_conn) == dict.fromkeys(ALL_TABLE_PRIVILEGES, False)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT version_num FROM alembic_version",  # not required by the app: denied too
        "INSERT INTO alembic_version (version_num) VALUES ('forged')",
        "UPDATE alembic_version SET version_num = 'forged'",
        "DELETE FROM alembic_version",
        "TRUNCATE alembic_version",
    ],
)
async def test_app_role_cannot_read_or_modify_migration_state(
    app_conn: asyncpg.Connection, sql: str
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
        await app_conn.execute(sql)


async def test_owner_role_maintains_migration_state(
    migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    head = _head(migrated_postgres)
    assert await owner_conn.fetchval("SELECT version_num FROM alembic_version") == head
    # Exercise every write the migration tooling needs, then roll back.
    tx = owner_conn.transaction()
    await tx.start()
    try:
        updated = await owner_conn.execute("UPDATE alembic_version SET version_num = 'x'")
        assert updated == "UPDATE 1"
        assert await owner_conn.execute("DELETE FROM alembic_version") == "DELETE 1"
        await owner_conn.execute("INSERT INTO alembic_version (version_num) VALUES ($1)", head)
    finally:
        await tx.rollback()
    assert await owner_conn.fetchval("SELECT version_num FROM alembic_version") == head


def test_alembic_tooling_still_works_as_owner(migrated_postgres: PostgresInfo) -> None:
    cfg = alembic_config(migrated_postgres.owner_url)
    command.downgrade(cfg, "0003")
    command.upgrade(cfg, "head")
    command.stamp(cfg, "head")  # writes alembic_version directly


async def test_upgrade_from_0003_revokes_previously_granted_privileges(
    migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    """Existing databases: at 0003 the table carried the bootstrap's default DML grants."""
    cfg = alembic_config(migrated_postgres.owner_url)
    await _alembic(command.downgrade, cfg, "0003")
    try:
        # Recreate the pre-fix state of an existing database at revision 0003.
        await owner_conn.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON public.alembic_version TO nexus_app"
        )
        assert (await _app_privileges(owner_conn))["DELETE"] is True
    finally:
        await _alembic(command.upgrade, cfg, "head")
    assert await _app_privileges(owner_conn) == dict.fromkeys(ALL_TABLE_PRIVILEGES, False)


async def test_downgrade_never_rewidens_privileges(
    migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    cfg = alembic_config(migrated_postgres.owner_url)
    await _alembic(command.downgrade, cfg, "0003")
    try:
        assert await _app_privileges(owner_conn) == dict.fromkeys(ALL_TABLE_PRIVILEGES, False)
    finally:
        await _alembic(command.upgrade, cfg, "head")


async def test_bootstrap_rerun_cannot_regrant_migration_state(
    migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection, app_conn: asyncpg.Connection
) -> None:
    """Regression guard: a future bootstrap change that grants on existing tables fails here."""
    await run_bootstrap(migrated_postgres)
    await run_bootstrap(migrated_postgres)
    assert await _app_privileges(owner_conn) == dict.fromkeys(ALL_TABLE_PRIVILEGES, False)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await app_conn.execute("UPDATE alembic_version SET version_num = 'forged'")


async def test_default_privileges_cannot_regrant_on_existing_alembic_table(
    owner_conn: asyncpg.Connection,
) -> None:
    """Default privileges only apply to objects created later; alembic_version already exists, so
    the bootstrap's ALTER DEFAULT PRIVILEGES can never reach it again."""
    acl = await owner_conn.fetchval(
        "SELECT relacl::text FROM pg_class WHERE relname = 'alembic_version' "
        "AND relnamespace = 'public'::regnamespace"
    )
    assert "nexus_app" not in (acl or "")
