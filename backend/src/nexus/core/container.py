"""Composition root: builds and owns process-wide resources.

Resources are created once per process (API lifespan, or per worker process) and passed to code
explicitly (FastAPI dependencies / function arguments) instead of being imported as globals, so
tests can substitute fakes without monkeypatching.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nexus.core.config import Settings
from nexus.core.db import create_engine, create_session_factory
from nexus.core.health import BrokerCheck, DatabaseCheck, HealthCheck, RedisCheck
from nexus.core.storage import ObjectStorage, S3ObjectStorage


@dataclass(slots=True)
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    storage: ObjectStorage
    health_checks: Sequence[HealthCheck]
    _stack: AsyncExitStack = field(default_factory=AsyncExitStack, repr=False)

    @classmethod
    async def create(cls, settings: Settings) -> Container:
        stack = AsyncExitStack()
        try:
            engine = create_engine(settings)
            stack.push_async_callback(engine.dispose)

            redis: Redis = Redis.from_url(
                settings.redis_url.get_secret_value(),
                socket_connect_timeout=settings.readiness_timeout_seconds,
                health_check_interval=30,
            )
            stack.push_async_callback(redis.aclose)

            storage = await stack.enter_async_context(S3ObjectStorage.from_settings(settings))

            checks: list[HealthCheck] = [
                DatabaseCheck(engine),
                RedisCheck(redis),
                BrokerCheck(
                    settings.celery_broker_url.get_secret_value(),
                    connect_timeout=settings.readiness_timeout_seconds,
                ),
            ]
        except BaseException:
            await stack.aclose()
            raise
        return cls(
            settings=settings,
            engine=engine,
            session_factory=create_session_factory(engine),
            redis=redis,
            storage=storage,
            health_checks=checks,
            _stack=stack,
        )

    async def aclose(self) -> None:
        await self._stack.aclose()
