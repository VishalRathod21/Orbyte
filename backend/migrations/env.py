"""Alembic environment (async, asyncpg).

URL resolution order:
1. ``config.attributes["database_url"]`` (programmatic use, e.g. integration tests)
2. ``NEXUS_DATABASE_MIGRATION_URL`` (nexus_owner role) via MigrationSettings

Migrations always run as the schema owner, never as the runtime ``nexus_app`` role.
"""

from __future__ import annotations

import asyncio

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from nexus.core.config import MigrationSettings
from nexus.core.orm import Base

# M1+: import each module's models here so autogenerate sees them, e.g.
#   import nexus.modules.identity.models

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    url = config.attributes.get("database_url")
    if url:
        return str(url)
    return MigrationSettings().database_migration_url.get_secret_value()


def _configure(connection: Connection | None = None, url: str | None = None) -> None:
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        compare_type=True,
        transaction_per_migration=True,
        literal_binds=connection is None,
        dialect_opts={"paramstyle": "named"} if connection is None else {},
    )


def run_migrations_offline() -> None:
    """Emit SQL to stdout (``alembic upgrade head --sql``) for review / DBA-applied changes."""
    _configure(url=_database_url())
    with context.begin_transaction():
        context.run_migrations()


def _run_sync(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(
        _database_url(),
        pool_pre_ping=True,
        connect_args={"server_settings": {"application_name": "nexus-migrate"}},
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_sync)
            await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
