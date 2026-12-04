"""Composition root: builds and owns process-wide resources.

Resources are created once per process (API lifespan, or per worker process) and passed to code
explicitly (FastAPI dependencies / function arguments) instead of being imported as globals, so
tests can substitute fakes without monkeypatching.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from nexus.core.config import Settings
from nexus.core.db import create_engine
from nexus.core.health import BrokerCheck, DatabaseCheck, HealthCheck, RedisCheck
from nexus.core.storage import ObjectStorage, S3ObjectStorage
from nexus.core.tenancy import TenantDatabase
from nexus.core.vectorstore import QdrantCheck, TenantVectorStore, create_qdrant_client


@dataclass(slots=True)
class Container:
    settings: Settings
    # Infrastructure only (health checks, disposal). Application code uses `db`.
    engine: AsyncEngine
    # The only sanctioned database entry point: db.scoped(ctx) / db.preauth(lookup) (ADR-0011).
    db: TenantDatabase
    redis: Redis
    storage: ObjectStorage
    health_checks: Sequence[HealthCheck]
    # Tenant-scoped chunk vectors (ADR-0025); None when Qdrant is not configured. Read-only in
    # the API, admin in the worker (the process's declared NEXUS_QDRANT_ACCESS).
    vectors: TenantVectorStore | None = None
    _stack: AsyncExitStack = field(default_factory=AsyncExitStack, repr=False)

    @classmethod
    async def create(cls, settings: Settings) -> Container:
        stack = AsyncExitStack()
        try:
            engine = create_engine(settings)
            stack.push_async_callback(engine.dispose)
            db = TenantDatabase(engine)

            redis: Redis = Redis.from_url(
                settings.redis_url.get_secret_value(),
                socket_connect_timeout=settings.readiness_timeout_seconds,
                health_check_interval=30,
            )
            stack.push_async_callback(redis.aclose)

            storage = await stack.enter_async_context(S3ObjectStorage.from_settings(settings))

            checks: list[HealthCheck] = [
                DatabaseCheck(db),
                RedisCheck(redis),
                BrokerCheck(
                    settings.celery_broker_url.get_secret_value(),
                    connect_timeout=settings.readiness_timeout_seconds,
                ),
            ]
            # Qdrant (ADR-0022) only when configured; unset keeps M0 readiness unchanged.
            vectors: TenantVectorStore | None = None
            if settings.qdrant_url is not None and settings.qdrant_access is not None:
                qdrant = create_qdrant_client(settings)
                stack.push_async_callback(qdrant.close)
                checks.append(QdrantCheck(qdrant))
                vectors = TenantVectorStore(qdrant, access=settings.qdrant_access)
        except BaseException:
            await stack.aclose()
            raise
        return cls(
            settings=settings,
            engine=engine,
            db=db,
            redis=redis,
            storage=storage,
            health_checks=checks,
            vectors=vectors,
            _stack=stack,
        )

    async def aclose(self) -> None:
        await self._stack.aclose()


@asynccontextmanager
async def database_only(settings: Settings) -> AsyncIterator[TenantDatabase]:
    """Just the tenancy gateway, for operator CLI commands that need no Redis, broker or S3.

    Same runtime role, same runtime guard and the same scoped contexts as the API.
    """
    engine = create_engine(settings)
    try:
        yield TenantDatabase(engine)
    finally:
        await engine.dispose()
