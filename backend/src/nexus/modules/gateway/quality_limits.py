"""Per-workspace admission for quality-tier model routes (task G2.13, ADR-0035).

A quality route (G2.12, ``tier = "quality"``, e.g. ``qwen3:14b``) is slow and memory-heavy, and
all workspaces share one Ollama server. Two limits protect it, enforced **together, atomically,
in one Redis Lua script** (Redis already backs the auth rate limits and task locks):

* **Concurrency:** at most ``max_concurrent`` quality requests in flight per workspace. A permit
  is a *lease*: a member of a per-workspace sorted set scored by its expiry time (the route's
  deadline plus a margin). It is released explicitly when the request ends (success, failure,
  timeout or cancellation); if the process dies first, the lease simply expires, so a permit
  can never leak permanently. Expired leases are purged before every admission.
* **Daily quota:** at most ``requests_per_day`` *admitted* quality requests per workspace per UTC
  day (fixed window). A request refused for concurrency does not count. ``0`` disables it.

Because both checks and both writes happen in one script, two concurrent requests can never both
take the last permit or the last unit of quota, and the guarantee holds across API processes and
replicas **as long as they share this one Redis** (the Compose topology). Redis' own clock
(``TIME``) scores the leases, so replicas' clocks don't matter for them.

**Fail closed:** if Redis can't be reached, quality requests are refused (503); standard routes
never touch this module. Keys hold the tenant id only; no content.
"""

from __future__ import annotations

import datetime as dt
import secrets
import uuid
from dataclasses import dataclass
from typing import Any, Final

from redis.exceptions import RedisError

from nexus.core.logging import get_logger

log = get_logger(__name__)

_PREFIX: Final = "nexus:llmq"
# Lease margin beyond the route's deadline: a request still running its usage write keeps its
# permit; a crashed process's permit expires shortly after the deadline.
LEASE_MARGIN_SECONDS: Final = 30
CONCURRENCY_RETRY_AFTER: Final = 2
UNAVAILABLE_RETRY_AFTER: Final = 5

# KEYS[1] leases (sorted set), KEYS[2] today's quota counter.
# ARGV: token, lease_ms, max_concurrent, quota (0 = none), quota_ttl_seconds.
# Returns {status, used, seconds_until_utc_midnight}: 0 admitted, 1 concurrency, 2 quota.
_ADMIT: Final = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local reset = 86400 - (tonumber(t[1]) % 86400)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then
  return {1, 0, reset}
end
local quota = tonumber(ARGV[4])
local used = 0
if quota > 0 then
  used = tonumber(redis.call('GET', KEYS[2]) or '0')
  if used >= quota then
    return {2, used, reset}
  end
  used = redis.call('INCR', KEYS[2])
  redis.call('EXPIRE', KEYS[2], tonumber(ARGV[5]))
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]) + 60000)
return {0, used, reset}
"""


class QualityConcurrencyLimited(Exception):  # noqa: N818 - a decision, not a failure
    pass


class QualityQuotaExceeded(Exception):  # noqa: N818
    def __init__(self, retry_after: int) -> None:
        super().__init__("quality quota exceeded")
        self.retry_after = max(1, retry_after)


class QualityLimiterUnavailable(Exception):  # noqa: N818
    pass


@dataclass(frozen=True, slots=True)
class Permit:
    tenant_id: uuid.UUID
    token: str
    quota_used: int  # admitted quality requests today, this one included (0: no quota)


@dataclass(frozen=True, slots=True)
class QualityLimits:
    max_concurrent: int  # per workspace, >= 1
    requests_per_day: int  # per workspace per UTC day; 0 = no quota


def _leases_key(tenant_id: uuid.UUID) -> str:
    return f"{_PREFIX}:leases:{tenant_id}"


def _quota_key(tenant_id: uuid.UUID, day: dt.date) -> str:
    return f"{_PREFIX}:quota:{tenant_id}:{day.isoformat()}"


class QualityAdmission:
    def __init__(
        self,
        redis: Any,  # redis.asyncio.Redis (or a test double with eval/zrem)
        limits: QualityLimits,
        *,
        today: Any = lambda: dt.datetime.now(dt.UTC).date(),
    ) -> None:
        self._redis = redis
        self.limits = limits
        self._today = today

    async def acquire(self, tenant_id: uuid.UUID, *, lease_seconds: float) -> Permit:
        """Admit one quality request for this workspace or raise; never blocks or queues."""
        token = secrets.token_hex(16)
        try:
            status, used, reset = await self._redis.eval(
                _ADMIT, 2, _leases_key(tenant_id), _quota_key(tenant_id, self._today()),
                token, int(lease_seconds * 1000), self.limits.max_concurrent,
                self.limits.requests_per_day, 2 * 86400,
            )  # fmt: skip
        except (RedisError, OSError) as exc:
            log.warning("llm_quality_limiter_unavailable", exc_type=type(exc).__name__)
            raise QualityLimiterUnavailable() from None
        if int(status) == 1:
            raise QualityConcurrencyLimited()
        if int(status) == 2:
            raise QualityQuotaExceeded(int(reset))
        return Permit(tenant_id, token, int(used))

    async def release(self, permit: Permit) -> None:
        """Best effort: if this fails the lease still expires on its own."""
        try:
            await self._redis.zrem(_leases_key(permit.tenant_id), permit.token)
        except (RedisError, OSError) as exc:
            log.warning("llm_quality_permit_release_failed", exc_type=type(exc).__name__)
