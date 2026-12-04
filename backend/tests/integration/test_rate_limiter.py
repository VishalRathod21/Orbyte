"""Fail-closed rate limiter against real Redis (U3: throttle, never lock out)."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from nexus.core.security.rate_limit import (
    AuthRateLimiter,
    RateLimitedError,
    RateLimiterUnavailableError,
    RateLimitPolicy,
    _progressive_delay,
)


@pytest.fixture
async def redis_client(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(f"{redis_url}/4")
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


def email() -> str:
    return f"rl-{secrets.token_hex(4)}@example.com"


def test_progressive_delay_is_exponential_and_capped() -> None:
    assert [_progressive_delay(n, 3, 300) for n in range(0, 12)] == [
        0, 0, 0, 1, 2, 4, 8, 16, 32, 64, 128, 256,
    ]  # fmt: skip
    assert _progressive_delay(50, 3, 300) == 300


async def test_pair_throttle_after_free_failures(redis_client: Redis) -> None:
    limiter = AuthRateLimiter(redis_client, RateLimitPolicy(pair_free_failures=2))
    target = email()
    for _ in range(2):
        await limiter.check_login(target, "10.0.0.1")
        await limiter.record_login_failure(target, "10.0.0.1")
    with pytest.raises(RateLimitedError) as exc:
        await limiter.check_login(target, "10.0.0.1")
    assert exc.value.scope == "pair"
    await limiter.check_login(target, "10.0.0.2")  # same account, other IP: not locked out


async def test_success_resets_pair(redis_client: Redis) -> None:
    limiter = AuthRateLimiter(redis_client, RateLimitPolicy(pair_free_failures=1))
    target = email()
    await limiter.record_login_failure(target, "10.0.0.3")
    with pytest.raises(RateLimitedError):
        await limiter.check_login(target, "10.0.0.3")
    await limiter.record_login_success(target, "10.0.0.3")
    await limiter.check_login(target, "10.0.0.3")


async def test_email_soft_throttle_across_ips(redis_client: Redis) -> None:
    limiter = AuthRateLimiter(
        redis_client, RateLimitPolicy(pair_free_failures=100, email_failures_per_hour=3,
                                      email_max_delay_seconds=60),
    )  # fmt: skip
    target = email()
    for i in range(3):
        await limiter.record_login_failure(target, f"10.1.0.{i}")
    with pytest.raises(RateLimitedError) as exc:
        await limiter.check_login(target, "10.1.0.200")
    assert exc.value.scope == "email"
    assert exc.value.retry_after <= 60  # short and capped: a throttle, not a lockout


async def test_ip_limit(redis_client: Redis) -> None:
    limiter = AuthRateLimiter(redis_client, RateLimitPolicy(login_ip_per_minute=2))
    await limiter.check_login(email(), "10.2.0.1")
    await limiter.check_login(email(), "10.2.0.1")
    with pytest.raises(RateLimitedError) as exc:
        await limiter.check_login(email(), "10.2.0.1")
    assert exc.value.scope == "ip"


async def test_emails_are_hashed_in_redis_keys(redis_client: Redis) -> None:
    limiter = AuthRateLimiter(redis_client, RateLimitPolicy())
    target = email()
    await limiter.record_login_failure(target, "10.3.0.1")
    keys = [k.decode() async for k in redis_client.scan_iter("nexus:rl:*")]
    assert keys
    assert all(target not in k and "10.3.0.1" not in k for k in keys)


async def test_unavailable_redis_fails_closed(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    dead = Redis.from_url("redis://:hunter2secret@127.0.0.1:1/0", socket_connect_timeout=0.5)
    limiter = AuthRateLimiter(dead, RateLimitPolicy(unavailable_retry_after=17))
    try:
        for call in (limiter.check_login(email(), "10.4.0.1"),
                     limiter.record_login_failure(email(), "10.4.0.1"),
                     limiter.check_signup("10.4.0.1")):  # fmt: skip
            with pytest.raises(RateLimiterUnavailableError) as exc:
                await call
            assert exc.value.retry_after == 17
    finally:
        await dead.aclose()
    # The fail-closed path says why (exception type), without leaking credentials.
    # structlog may be bound to an earlier stream in a full run: check stdout AND the records.
    records = [r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in caplog.records]
    out = capsys.readouterr().out + "\n" + "\n".join(records)
    assert "rate_limiter_redis_error" in out
    # Refused locally on Linux; on Windows the stack retries refused connects, so a timeout.
    # Rendered as "error=TimeoutError" on stdout, or {'error': 'TimeoutError'} in a log record.
    assert re.search(r"error['\"]?(=|: )['\"]?(Connection|Timeout)Error", out), out
    assert "hunter2secret" not in out
