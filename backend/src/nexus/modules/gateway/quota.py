"""Per-workspace daily request quota for every model route (Phase 2, ADR-0041).

Quality routes have had their own concurrency and daily quota since G2.13 (``quality_limits``).
This adds one more, optional limit that covers **all** routes, standard ones included: at most
``NEXUS_LLM_REQUESTS_PER_DAY_PER_WORKSPACE`` model requests per workspace per UTC day. ``0`` (the
default) disables it, so a deployment that does not set it behaves exactly as before.

* Counted per request, not per attempt: the one permitted retry and a fallback do not count again.
* A request refused for this quota is answered 429 ``workspace_quota_exceeded`` with a
  ``Retry-After`` until UTC midnight, and nothing is sent to a provider.
* One atomic Redis ``INCR`` with an expiry, so concurrent requests can never both take the last
  unit (across API processes that share the Redis).
* **Fail closed** when the quota is enabled and Redis cannot be reached (503
  ``quota_unavailable``), as for quality routes: an unenforceable limit is not silently dropped.
* Keys hold the tenant id and the date only.
* System tasks (the shadow judge) are not counted: their load is bounded by their own design and
  they must not consume a workspace's interactive allowance.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final

from redis.exceptions import RedisError

from nexus.core.logging import get_logger

log = get_logger(__name__)

_PREFIX: Final = "nexus:llmday"
# INCR and set the expiry on the first use of the day's key, in one round trip.
_TAKE: Final = """
local used = redis.call('INCR', KEYS[1])
if used == 1 then redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1])) end
return used
"""


class WorkspaceQuotaExceeded(Exception):  # noqa: N818 - a refusal, not an error
    def __init__(self, retry_after: int) -> None:
        super().__init__("workspace_quota_exceeded")
        self.retry_after = retry_after


class WorkspaceQuotaUnavailable(Exception):  # noqa: N818 - fail-closed refusal
    pass


def _seconds_to_midnight(now: dt.datetime) -> int:
    tomorrow = (now + dt.timedelta(days=1)).date()
    midnight = dt.datetime.combine(tomorrow, dt.time(), tzinfo=dt.UTC)
    return max(1, int((midnight - now).total_seconds()))


class WorkspaceQuota:
    def __init__(self, redis: Any, *, requests_per_day: int, clock: Any = None) -> None:
        self._redis = redis
        self.requests_per_day = requests_per_day
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))
        self._script = redis.register_script(_TAKE) if redis is not None else None

    @property
    def enabled(self) -> bool:
        return self.requests_per_day > 0

    async def take(self, tenant_id: uuid.UUID) -> None:
        """Count one request; raise when the day's quota is used up or cannot be checked."""
        if not self.enabled:
            return
        now = self._clock()
        reset = _seconds_to_midnight(now)
        if self._script is None:
            raise WorkspaceQuotaUnavailable()
        key = f"{_PREFIX}:{tenant_id}:{now.date().isoformat()}"
        try:
            used = int(await self._script(keys=[key], args=[reset + 3600]))
        except (RedisError, OSError) as exc:
            log.error("llm_workspace_quota_unavailable", exc_type=type(exc).__name__)
            raise WorkspaceQuotaUnavailable() from None
        if used > self.requests_per_day:
            log.info("llm_workspace_quota_exceeded", limit=self.requests_per_day)
            raise WorkspaceQuotaExceeded(retry_after=reset)
