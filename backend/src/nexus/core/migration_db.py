"""A single connection with the migration role's credentials, for operator configuration commands.

Catalog and platform-budget loading and activation and counter unfreezing run **only** with
migration credentials (ADR-0020 D1 and D6), never through the runtime ``TenantDatabase``. This is a
plain connection from ``NEXUS_DATABASE_MIGRATION_URL``; it does not use the runtime engine module.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from nexus.core.config import MigrationSettings

# Re-exported so modules can type the connection without importing SQLAlchemy's async API
# (banned outside core, ADR-0011).
__all__ = ["AsyncConnection", "migration_connection"]


@asynccontextmanager
async def migration_connection(
    settings: MigrationSettings | None = None, *, url: str | None = None
) -> AsyncIterator[AsyncConnection]:
    """Yield one connection as the migration role. ``url`` overrides the settings (tests)."""
    dsn = url or (settings or MigrationSettings()).database_migration_url.get_secret_value()
    engine = create_async_engine(dsn, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            yield conn
    finally:
        await engine.dispose()
