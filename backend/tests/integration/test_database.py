"""Database roles, privileges and migrations against real PostgreSQL + pgvector."""

from __future__ import annotations

import asyncpg
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text

from nexus.core.db import create_engine
from tests.conftest import build_settings
from tests.integration.conftest import (
    BOOTSTRAP_SQL,
    PostgresInfo,
    alembic_config,
    run_bootstrap,
)


async def _fetchval(dsn: str, query: str) -> object:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(query)
    finally:
        await conn.close()


async def test_roles_have_least_privilege_attributes(migrated_postgres: PostgresInfo) -> None:
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.superuser_dsn)
    try:
        rows = await conn.fetch(
            "SELECT rolname, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolcanlogin "
            "FROM pg_roles WHERE rolname IN ('nexus_owner', 'nexus_app')"
        )
    finally:
        await conn.close()
    roles = {r["rolname"]: r for r in rows}
    assert set(roles) == {"nexus_owner", "nexus_app"}
    for r in roles.values():
        assert r["rolcanlogin"]
        assert not r["rolsuper"]
        assert not r["rolbypassrls"]  # RLS (M1) must apply to these roles
        assert not r["rolcreatedb"]
        assert not r["rolcreaterole"]


async def test_app_role_cannot_create_objects(migrated_postgres: PostgresInfo) -> None:
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.dsn("nexus_app", pg.app_password))
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("CREATE TABLE should_fail (id int)")
    finally:
        await conn.close()


async def test_app_role_gets_dml_on_owner_tables_via_default_privileges(
    migrated_postgres: PostgresInfo,
) -> None:
    pg = migrated_postgres
    owner = await asyncpg.connect(pg.dsn("nexus_owner", pg.owner_password))
    try:
        await owner.execute("CREATE TABLE IF NOT EXISTS _priv_probe (id int primary key)")
        app = await asyncpg.connect(pg.dsn("nexus_app", pg.app_password))
        try:
            await app.execute("INSERT INTO _priv_probe VALUES (1) ON CONFLICT DO NOTHING")
            assert await app.fetchval("SELECT count(*) FROM _priv_probe") == 1
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app.execute("DROP TABLE _priv_probe")  # not the owner
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app.execute("TRUNCATE _priv_probe")  # TRUNCATE not granted
        finally:
            await app.close()
    finally:
        await owner.execute("DROP TABLE IF EXISTS _priv_probe")
        await owner.close()


async def test_app_role_has_statement_timeout(migrated_postgres: PostgresInfo) -> None:
    pg = migrated_postgres
    value = await _fetchval(pg.dsn("nexus_app", pg.app_password), "SHOW statement_timeout")
    assert value == "30s"


async def test_extensions_installed(migrated_postgres: PostgresInfo) -> None:
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.dsn("nexus_app", pg.app_password))
    try:
        exts = {r["extname"] for r in await conn.fetch("SELECT extname FROM pg_extension")}
        assert {"vector", "citext"} <= exts
        # pgvector actually works for the runtime role
        assert await conn.fetchval("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector") == 1.0
    finally:
        await conn.close()


async def test_migration_head_applied_and_owned_by_owner(migrated_postgres: PostgresInfo) -> None:
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.superuser_dsn)
    try:
        head = ScriptDirectory.from_config(alembic_config(pg.owner_url)).get_current_head()
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == head
        owner = await conn.fetchval(
            "SELECT tableowner FROM pg_tables WHERE tablename = 'alembic_version'"
        )
        assert owner == "nexus_owner"
    finally:
        await conn.close()


def test_downgrade_and_reupgrade_roundtrip(migrated_postgres: PostgresInfo) -> None:
    cfg = alembic_config(migrated_postgres.owner_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


async def test_bootstrap_is_idempotent(migrated_postgres: PostgresInfo) -> None:
    await run_bootstrap(migrated_postgres)  # second run must not fail
    value = await _fetchval(
        migrated_postgres.dsn("nexus_app", migrated_postgres.app_password), "SELECT 1"
    )
    assert value == 1


async def test_bootstrap_refuses_to_run_without_passwords(postgres: PostgresInfo) -> None:
    conn = await asyncpg.connect(postgres.superuser_dsn)  # no nexus.* session settings
    try:
        with pytest.raises(asyncpg.RaiseError, match="must be set"):
            await conn.execute(BOOTSTRAP_SQL.read_text(encoding="utf-8"))
    finally:
        await conn.close()


async def test_runtime_engine_connects_as_app_role(migrated_postgres: PostgresInfo) -> None:
    engine = create_engine(build_settings(database_url=migrated_postgres.app_url))
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT current_user"))).scalar() == "nexus_app"
            app_name = (await conn.execute(text("SHOW application_name"))).scalar()
            assert app_name == "nexus"
    finally:
        await engine.dispose()
