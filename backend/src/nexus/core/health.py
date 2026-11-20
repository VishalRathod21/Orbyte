"""Dependency health checks used by the readiness probe.

Liveness (``/healthz``) never touches dependencies. Readiness (``/readyz``) runs every registered
:class:`HealthCheck` concurrently, each bounded by a timeout, so one hung dependency cannot hang
the probe.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from kombu import Connection
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


class HealthCheck(Protocol):
    name: str

    async def check(self) -> None:
        """Return normally if healthy; raise on failure."""


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    healthy: bool
    latency_ms: float
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return all(c.healthy for c in self.checks)


async def _run_one(check: HealthCheck, timeout_seconds: float) -> CheckResult:
    start = time.perf_counter()
    try:
        async with asyncio.timeout(timeout_seconds):
            await check.check()
    except TimeoutError:
        error: str | None = f"timed out after {timeout_seconds:.1f}s"
    except Exception as exc:  # report any dependency failure as unhealthy
        # Only the exception type is exposed: messages can contain hosts or credentials.
        error = type(exc).__name__
    else:
        error = None
    latency = round((time.perf_counter() - start) * 1000, 2)
    return CheckResult(name=check.name, healthy=error is None, latency_ms=latency, error=error)


async def run_checks(checks: Sequence[HealthCheck], timeout_seconds: float) -> ReadinessReport:
    results = await asyncio.gather(*(_run_one(c, timeout_seconds) for c in checks))
    return ReadinessReport(checks=list(results))


class DatabaseCheck:
    name = "database"

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def check(self) -> None:
        async with self._engine.connect() as conn:
            await conn.execute(text("SELECT 1"))


class RedisCheck:
    name = "redis"

    def __init__(self, client: Redis) -> None:
        self._client = client

    async def check(self) -> None:
        if not await self._client.ping():
            raise ConnectionError("redis ping returned false")


class BrokerCheck:
    """Opens (and closes) an AMQP connection. kombu is synchronous, so run it in a thread."""

    name = "broker"

    def __init__(self, broker_url: str, connect_timeout: float) -> None:
        self._url = broker_url
        self._timeout = connect_timeout

    def _connect(self) -> None:
        with Connection(self._url, connect_timeout=self._timeout) as conn:
            conn.connect()

    async def check(self) -> None:
        await asyncio.to_thread(self._connect)
