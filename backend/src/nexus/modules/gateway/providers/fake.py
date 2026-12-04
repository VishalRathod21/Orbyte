"""Deterministic, offline provider for tests and local demos (ADR-0024).

It never opens a socket and is not external, so it works in a ``local_only`` workspace. The answer
is a pure function of the request: the last user message, cut to the output cap. Token counts are
whitespace-separated word counts. Startup refuses a routes file that uses it in staging or
production.

Tests can script failures: ``FakeProvider(script=[ProviderNotSentError(), None])`` raises on the
first call and answers on the second. Every request is recorded in ``calls``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable

from nexus.modules.gateway.providers.base import (
    ProviderError,
    ProviderRequest,
    ProviderResult,
    StreamItem,
)

FAKE_PROVIDER = "fake"


class FakeProvider:
    name = FAKE_PROVIDER
    external = False

    def __init__(self, script: Iterable[ProviderError | ProviderResult | None] = ()) -> None:
        self._script = list(script)
        self.calls: list[ProviderRequest] = []

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        self.calls.append(request)
        step = self._script.pop(0) if self._script else None
        if isinstance(step, ProviderError):
            raise step
        if isinstance(step, ProviderResult):
            return step
        last_user = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
        words = last_user.split()
        kept = words[: request.max_output_tokens]
        return ProviderResult(
            content="FAKE: " + " ".join(kept),
            finish_reason="length" if len(kept) < len(words) else "stop",
            input_tokens=sum(len(m.content.split()) for m in request.messages),
            output_tokens=len(kept),
            provider_request_id=f"fake-{len(self.calls)}",
        )

    async def stream(
        self, request: ProviderRequest, *, time_left: float
    ) -> AsyncIterator[StreamItem]:
        """Phase 3: the same answer as ``complete``, one word per delta, then the result."""
        result = await self.complete(request, time_left=time_left)
        words = result.content.split(" ")
        for index, word in enumerate(words):
            yield word if index == 0 else " " + word
        yield result
