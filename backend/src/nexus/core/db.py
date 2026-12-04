"""Runtime database engine (infrastructure only).

Only core infrastructure (the container, ``nexus.core.tenancy``) may import this module.
Application code obtains sessions exclusively through ``TenantDatabase.scoped()`` /
``preauth()`` (ADR-0011); import-linter forbids modules, API and tasks from importing it.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from nexus.core.config import Settings


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_timeout=settings.database_pool_timeout_seconds,
        pool_pre_ping=True,
        connect_args={
            "server_settings": {
                "application_name": settings.service_name,
                "statement_timeout": str(settings.database_statement_timeout_ms),
            },
        },
    )
