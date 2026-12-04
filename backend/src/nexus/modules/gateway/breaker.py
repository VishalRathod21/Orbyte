"""Per-provider circuit breakers (Phase 2, gateway completion; ADR-0041).

When a provider keeps failing, sending it more requests only adds a full timeout to every user's
wait. A breaker per provider counts **consecutive** failures that say the provider itself is
unwell (it could not be reached, timed out, or answered 5xx); after ``threshold`` of them it
*opens* and the gateway refuses requests for that provider at once (503
``provider_circuit_open``, with ``Retry-After``) for ``cooldown`` seconds. Then one request is let
through (*half-open*): success closes the breaker, failure opens it again.

Deliberately not counted: a rejected request (4xx other than 429), an authentication failure, a
malformed answer and rate limiting. Those say something about the request or the account, not
about whether the provider is up, and opening the breaker for them would hide a configuration
problem behind "circuit open".

State lives in each API process (no Redis). With several processes each learns on its own, which
costs at most ``threshold`` extra failures per process. That keeps the breaker free of a new
failure mode (a breaker that fails when Redis does). Nothing here holds content.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

DEFAULT_THRESHOLD: Final = 5
DEFAULT_COOLDOWN_SECONDS: Final = 30.0
# Error classes that mean "the provider is unwell" (ProviderError.error_class values).
TRIPPING_ERRORS: Final = frozenset(
    {"not_sent", "transport_error", "provider_timeout", "provider_unavailable", "invalid_status"}
)

CLOSED: Final = "closed"
OPEN: Final = "open"
HALF_OPEN: Final = "half_open"


@dataclass(slots=True)
class _State:
    failures: int = 0
    opened_at: float | None = None
    probing: bool = False


@dataclass(slots=True)
class CircuitBreakers:
    threshold: int = DEFAULT_THRESHOLD
    cooldown: float = DEFAULT_COOLDOWN_SECONDS
    clock: Callable[[], float] = time.monotonic
    _states: dict[str, _State] = field(default_factory=dict)

    def state(self, provider: str) -> str:
        current = self._states.get(provider)
        if current is None or current.opened_at is None:
            return CLOSED
        if self.clock() - current.opened_at < self.cooldown:
            return OPEN
        return HALF_OPEN

    def retry_after(self, provider: str) -> int:
        current = self._states.get(provider)
        if current is None or current.opened_at is None:
            return 0
        return max(1, int(self.cooldown - (self.clock() - current.opened_at)) + 1)

    def allow(self, provider: str) -> bool:
        """Whether a request may be sent now. In half-open state, exactly one at a time."""
        state = self.state(provider)
        if state == CLOSED:
            return True
        if state == OPEN:
            return False
        current = self._states[provider]
        if current.probing:
            return False
        current.probing = True
        return True

    def record_success(self, provider: str) -> None:
        self._states.pop(provider, None)

    def record_failure(self, provider: str, error_class: str) -> None:
        current = self._states.setdefault(provider, _State())
        current.probing = False
        if error_class not in TRIPPING_ERRORS:
            return
        current.failures += 1
        if current.opened_at is not None or current.failures >= self.threshold:
            current.opened_at = self.clock()

    def release_probe(self, provider: str) -> None:
        """A half-open probe ended without an answer either way (e.g. cancelled)."""
        current = self._states.get(provider)
        if current is not None:
            current.probing = False

    def snapshot(self) -> dict[str, dict[str, object]]:
        return {
            name: {
                "state": self.state(name),
                "consecutive_failures": current.failures,
                "retry_after_seconds": self.retry_after(name) if current.opened_at else 0,
            }
            for name, current in sorted(self._states.items())
        }
