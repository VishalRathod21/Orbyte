"""G2.13: the quality-route admission script against a real Redis (redis:7.4, Testcontainers).

These tests check what the unit tests can't: that the Lua script really is atomic under
concurrency, that leases expire on Redis' clock, and that the daily quota counts admitted requests
only. Each test uses its own Redis database number and fresh tenant ids.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from nexus.modules.gateway.quality_limits import (
    QualityAdmission,
    QualityConcurrencyLimited,
    QualityLimiterUnavailable,
    QualityLimits,
    QualityQuotaExceeded,
)

DB = 5  # not used by any other test module


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client: Redis = Redis.from_url(f"{redis_url}/{DB}")
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def admission(
    redis: Redis, *, concurrent: int = 1, per_day: int = 0, **kw: object
) -> QualityAdmission:
    return QualityAdmission(redis, QualityLimits(concurrent, per_day), **kw)


# ================================================================== concurrency


async def test_the_limit_holds_and_a_release_frees_the_permit(redis: Redis) -> None:
    adm, tenant = admission(redis, concurrent=1), uuid.uuid4()
    first = await adm.acquire(tenant, lease_seconds=60)
    with pytest.raises(QualityConcurrencyLimited):
        await adm.acquire(tenant, lease_seconds=60)
    await adm.release(first)
    second = await adm.acquire(tenant, lease_seconds=60)
    assert second.token != first.token


async def test_the_script_is_atomic_under_a_burst(redis: Redis) -> None:
    adm, tenant = admission(redis, concurrent=3), uuid.uuid4()
    results = await asyncio.gather(
        *(adm.acquire(tenant, lease_seconds=60) for _ in range(40)), return_exceptions=True
    )
    admitted = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, QualityConcurrencyLimited)]
    assert (len(admitted), len(refused)) == (3, 37)  # never more than the limit
    assert await redis.zcard(f"nexus:llmq:leases:{tenant}") == 3


async def test_workspaces_never_share_an_allowance(redis: Redis) -> None:
    adm = admission(redis, concurrent=1)
    a, b = uuid.uuid4(), uuid.uuid4()
    await adm.acquire(a, lease_seconds=60)
    await adm.acquire(b, lease_seconds=60)  # b is unaffected by a's permit
    for tenant in (a, b):
        with pytest.raises(QualityConcurrencyLimited):
            await adm.acquire(tenant, lease_seconds=60)


async def test_a_lost_permit_expires_on_its_own(redis: Redis) -> None:
    """A process that died mid-request never released its permit: the lease runs out."""
    adm, tenant = admission(redis, concurrent=1), uuid.uuid4()
    await adm.acquire(tenant, lease_seconds=0.3)  # never released
    with pytest.raises(QualityConcurrencyLimited):
        await adm.acquire(tenant, lease_seconds=60)
    await asyncio.sleep(0.5)
    await adm.acquire(tenant, lease_seconds=60)


async def test_two_processes_sharing_redis_share_the_limit(redis: Redis, redis_url: str) -> None:
    """Two API replicas = two clients on the same Redis: one allowance per workspace."""
    other: Redis = Redis.from_url(f"{redis_url}/{DB}")
    try:
        replica_a, replica_b = admission(redis, concurrent=1), admission(other, concurrent=1)
        tenant = uuid.uuid4()
        await replica_a.acquire(tenant, lease_seconds=60)
        with pytest.raises(QualityConcurrencyLimited):
            await replica_b.acquire(tenant, lease_seconds=60)
    finally:
        await other.aclose()


# ================================================================== daily quota


async def test_the_quota_counts_admitted_requests_and_reports_the_reset(redis: Redis) -> None:
    adm, tenant = admission(redis, concurrent=1, per_day=2), uuid.uuid4()
    first = await adm.acquire(tenant, lease_seconds=60)
    assert first.quota_used == 1
    with pytest.raises(QualityConcurrencyLimited):  # refused for concurrency: not counted
        await adm.acquire(tenant, lease_seconds=60)
    await adm.release(first)
    second = await adm.acquire(tenant, lease_seconds=60)
    assert second.quota_used == 2
    await adm.release(second)
    with pytest.raises(QualityQuotaExceeded) as exc:
        await adm.acquire(tenant, lease_seconds=60)
    assert 1 <= exc.value.retry_after <= 86400  # seconds until the next UTC day
    assert await redis.zcard(f"nexus:llmq:leases:{tenant}") == 0  # a refusal takes no permit
    await admission(redis, concurrent=1, per_day=2).acquire(uuid.uuid4(), lease_seconds=60)


async def test_the_quota_window_is_the_utc_day(redis: Redis) -> None:
    day = [dt.date(2026, 11, 26)]
    adm, tenant = admission(redis, per_day=1, today=lambda: day[0]), uuid.uuid4()
    await adm.release(await adm.acquire(tenant, lease_seconds=60))
    with pytest.raises(QualityQuotaExceeded):
        await adm.acquire(tenant, lease_seconds=60)
    day[0] = dt.date(2026, 11, 27)  # a new UTC day: a fresh counter
    await adm.acquire(tenant, lease_seconds=60)
    ttl = await redis.ttl(f"nexus:llmq:quota:{tenant}:2026-11-27")
    assert 0 < ttl <= 2 * 86400  # counters clean themselves up


async def test_zero_means_no_daily_quota(redis: Redis) -> None:
    adm, tenant = admission(redis, concurrent=1, per_day=0), uuid.uuid4()
    for _ in range(25):
        permit = await adm.acquire(tenant, lease_seconds=60)
        assert permit.quota_used == 0
        await adm.release(permit)


# ================================================================== failure


async def test_an_unreachable_redis_fails_closed() -> None:
    dead: Redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    try:
        with pytest.raises(QualityLimiterUnavailable):
            await admission(dead).acquire(uuid.uuid4(), lease_seconds=60)
    finally:
        await dead.aclose()


async def test_a_failed_release_is_tolerated_and_the_lease_still_expires(redis: Redis) -> None:
    adm, tenant = admission(redis, concurrent=1), uuid.uuid4()
    permit = await adm.acquire(tenant, lease_seconds=0.3)
    dead: Redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    try:
        await admission(dead).release(permit)  # logged, never raised
    finally:
        await dead.aclose()
    await asyncio.sleep(0.5)
    await adm.acquire(tenant, lease_seconds=60)
