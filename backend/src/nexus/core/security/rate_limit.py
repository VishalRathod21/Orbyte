"""Fail-closed Redis rate limiting for authentication (plan §18.7, decisions D9 and U3).

U3 design: throttle, never lock out.

* **Per IP**: any login attempt from one address is capped per minute, so one source can't spray
  many accounts.
* **Per (email, IP) pair**: after N failures, each further attempt must wait a progressive delay
  (2^k seconds, capped). It's keyed by the pair, so an attacker elsewhere cannot lock the real user
  out of their own network. A successful login clears the pair.
* **Per email (all IPs)**: a high failure threshold triggers only a short, capped soft delay
  against distributed attacks. It slows attackers without becoming a lockout.

**Fail closed:** any Redis error raises :class:`RateLimiterUnavailableError`. Callers answer 503
instead of allowing unthrottled attempts. Emails are stored only as SHA-256 hashes in key names.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Final

from redis.asyncio import Redis
from redis.exceptions import RedisError

from nexus.core.config import Settings
from nexus.core.logging import get_logger

_PREFIX: Final = "nexus:rl"
log = get_logger(__name__)


class RateLimiterUnavailableError(Exception):
    """Redis is unreachable: the protected action must be rejected (fail closed)."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("rate limiter unavailable")
        self.retry_after = retry_after


class RateLimitedError(Exception):
    def __init__(self, retry_after: int, scope: str) -> None:
        super().__init__(f"rate limited ({scope})")
        self.retry_after = max(1, retry_after)
        self.scope = scope


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    login_ip_per_minute: int = 30
    pair_free_failures: int = 5
    pair_window_seconds: int = 900
    email_failures_per_hour: int = 50
    email_max_delay_seconds: int = 60
    max_delay_seconds: int = 300
    signup_per_hour: int = 5
    invitation_accept_per_window: int = 10
    invitation_accept_window_seconds: int = 900
    unavailable_retry_after: int = 30

    @classmethod
    def from_settings(cls, s: Settings) -> RateLimitPolicy:
        return cls(
            login_ip_per_minute=s.rate_limit_login_ip_per_minute,
            pair_free_failures=s.rate_limit_login_pair_free_failures,
            pair_window_seconds=s.rate_limit_login_pair_window_seconds,
            email_failures_per_hour=s.rate_limit_login_email_failures_per_hour,
            email_max_delay_seconds=s.rate_limit_login_email_max_delay_seconds,
            max_delay_seconds=s.rate_limit_max_delay_seconds,
            signup_per_hour=s.rate_limit_signup_per_hour,
            invitation_accept_per_window=s.rate_limit_invitation_accept_per_window,
            invitation_accept_window_seconds=s.rate_limit_invitation_accept_window_seconds,
            unavailable_retry_after=s.rate_limit_unavailable_retry_after_seconds,
        )


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _progressive_delay(failures: int, free: int, cap: int) -> int:
    if failures < free:
        return 0
    return int(min(2 ** (failures - free), cap))


class AuthRateLimiter:
    def __init__(self, redis: Redis, policy: RateLimitPolicy) -> None:
        self._redis = redis
        self.policy = policy

    async def _call(self, coro: Any) -> Any:
        try:
            return await coro
        except (RedisError, OSError) as exc:
            # Fail closed (D9), but say why: an auth outage must be diagnosable. Exception text
            # from redis-py carries host:port only, and the log pipeline redacts URL credentials.
            log.warning("rate_limiter_redis_error", error=type(exc).__name__, detail=str(exc)[:200])
            raise RateLimiterUnavailableError(self.policy.unavailable_retry_after) from exc

    # ------------------------------------------------------------------ keys

    @staticmethod
    def _ip_key(kind: str, ip: str, bucket: int) -> str:
        return f"{_PREFIX}:{kind}:ip:{_h(ip)}:{bucket}"

    @staticmethod
    def _pair_key(scope: str, subject: str, ip: str) -> str:
        return f"{_PREFIX}:{scope}:pair:{_h(subject + '|' + ip)}"

    @staticmethod
    def _email_key(email: str) -> str:
        return f"{_PREFIX}:login:email:{_h(email)}"

    # ------------------------------------------------------------------ login

    async def check_login(self, email: str, ip: str, *, scope: str = "login") -> None:
        """Raise RateLimitedError / RateLimiterUnavailableError before any password work."""
        now = int(time.time())
        bucket = now // 60
        ip_key = self._ip_key(scope, ip, bucket)
        pipe = self._redis.pipeline(transaction=True)
        pipe.incr(ip_key)
        pipe.expire(ip_key, 120)
        pipe.hgetall(self._pair_key(scope, email, ip))
        pipe.hgetall(self._email_key(email))
        attempts, _, pair, per_email = await self._call(pipe.execute())
        if int(attempts) > self.policy.login_ip_per_minute:
            raise RateLimitedError(60 - now % 60, "ip")
        for data, free, cap, name in (
            (pair, self.policy.pair_free_failures, self.policy.max_delay_seconds, "pair"),
            (
                per_email,
                self.policy.email_failures_per_hour,
                self.policy.email_max_delay_seconds,
                "email",
            ),
        ):
            failures = int(data.get(b"n", 0))
            delay = _progressive_delay(failures, free, cap)
            if delay:
                wait = int(data.get(b"t", 0)) + delay - now
                if wait > 0:
                    raise RateLimitedError(wait, name)

    async def record_login_failure(self, email: str, ip: str, *, scope: str = "login") -> None:
        now = int(time.time())
        pair_key = self._pair_key(scope, email, ip)
        pipe = self._redis.pipeline(transaction=True)
        pipe.hincrby(pair_key, "n", 1)
        pipe.hset(pair_key, "t", str(now))
        pipe.expire(pair_key, self.policy.pair_window_seconds)
        if scope == "login":
            email_key = self._email_key(email)
            pipe.hincrby(email_key, "n", 1)
            pipe.hset(email_key, "t", str(now))
            pipe.expire(email_key, 3600)
        await self._call(pipe.execute())

    async def record_login_success(self, email: str, ip: str, *, scope: str = "login") -> None:
        await self._call(self._redis.delete(self._pair_key(scope, email, ip)))

    # ------------------------------------------------------------------ signup

    async def check_signup(self, ip: str) -> None:
        now = int(time.time())
        key = self._ip_key("signup", ip, now // 3600)
        pipe = self._redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, 7200)
        count, _ = await self._call(pipe.execute())
        if int(count) > self.policy.signup_per_hour:
            raise RateLimitedError(3600 - now % 3600, "signup")

    # ------------------------------------------------------------------ invitation accept

    async def check_invitation_accept(self, ip: str) -> None:
        """Fixed window per client IP; counted before any token or password work."""
        now = int(time.time())
        window = self.policy.invitation_accept_window_seconds
        key = self._ip_key("invitation_accept", ip, now // window)
        pipe = self._redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, window * 2)
        count, _ = await self._call(pipe.execute())
        if int(count) > self.policy.invitation_accept_per_window:
            raise RateLimitedError(window - now % window, "invitation_accept")
