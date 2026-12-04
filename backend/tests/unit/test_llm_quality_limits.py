"""G2.13: per-route deadlines, the gateway's timeout backstop and quality-route admission (no I/O).

The Redis script itself is exercised against a real Redis in
``tests/integration/test_llm_quality_limits.py``; here the admission is a scripted double, so
every exit path of a quality request can be checked for its permit release.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from nexus.modules.gateway import errors
from nexus.modules.gateway.model_routes import (
    TIER_QUALITY,
    ModelRoute,
    ModelRoutes,
    parse_model_routes,
)
from nexus.modules.gateway.providers.base import (
    ProviderRejectedError,
    ProviderRequest,
    ProviderResult,
    ProviderTimeoutError,
)
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.quality_limits import (
    LEASE_MARGIN_SECONDS,
    QualityConcurrencyLimited,
    QualityLimiterUnavailable,
    QualityQuotaExceeded,
)
from nexus.modules.gateway.service import (
    QUALITY_MODELS_SETTING,
    GatewayService,
)
from tests.unit.test_llm_service import StubDb, cmd, user

LOCAL = ModelRoute("local", "ollama", "llama3.2:3b", 512, None)
QUALITY = ModelRoute("quality", "ollama", "qwen3:14b", 512, None, think=False, tier=TIER_QUALITY,
                     timeout_seconds=120.0)  # fmt: skip
FAST_TIMEOUT = ModelRoute("brief", "ollama", "llama3.2:3b", 512, None, timeout_seconds=0.2)
ROUTES = ModelRoutes((LOCAL, QUALITY, FAST_TIMEOUT))
OPTED_IN = {QUALITY_MODELS_SETTING: True}


class Ollama(FakeProvider):
    name = "ollama"


class Admission:
    """Scripted QualityAdmission: an exception to raise on acquire, else a permit."""

    def __init__(self, refuse: Exception | None = None) -> None:
        self.refuse = refuse
        self.acquired: list[tuple[uuid.UUID, float]] = []
        self.released: list[Any] = []

    @property
    def in_flight(self) -> int:
        return len(self.acquired) - len(self.released)

    async def acquire(self, tenant_id: uuid.UUID, *, lease_seconds: float) -> Any:
        if self.refuse is not None:
            raise self.refuse
        self.acquired.append((tenant_id, lease_seconds))
        return ("permit", len(self.acquired))

    async def release(self, permit: Any) -> None:
        self.released.append(permit)


class Hanging(Ollama):
    """A provider that never answers and ignores its deadline: only cancellation stops it."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = asyncio.Event()
        self.started = asyncio.Event()

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        self.calls.append(request)
        self.started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        raise AssertionError("unreachable")


def make(
    db: StubDb, provider: Any = None, admission: Any = ..., *, deadline: float = 60.0
) -> tuple[GatewayService, Any, Any]:
    ollama = provider if provider is not None else Ollama()
    adm: Any = Admission() if admission is ... else admission
    service = GatewayService(
        db, ROUTES, {"ollama": ollama}, deadline_seconds=deadline, max_concurrent=4,  # type: ignore[arg-type]
        quality_admission=adm,
    )  # fmt: skip
    return service, ollama, adm


# ================================================================== per-route deadlines


def test_timeout_seconds_is_per_route_and_optional() -> None:
    routes = parse_model_routes({"models": [
        {"alias": "local", "provider": "ollama", "model": "llama3.2:3b", "max_output_tokens": 8},
        {"alias": "quality", "provider": "ollama", "model": "qwen3:14b", "max_output_tokens": 8,
         "tier": "quality", "timeout_seconds": 120},
        {"alias": "brief", "provider": "ollama", "model": "x", "max_output_tokens": 8,
         "timeout_seconds": 1.5},
    ]})  # fmt: skip
    assert [r.timeout_seconds for r in routes.routes] == [None, 120.0, 1.5]


@pytest.mark.parametrize("value", [0, 0.5, 601, -1, True, "60", [60]])
def test_invalid_route_timeouts_are_refused(value: object) -> None:
    entry = {"alias": "m", "provider": "ollama", "model": "x", "max_output_tokens": 8}
    with pytest.raises(Exception, match="timeout_seconds: must be a number from 1 to 600"):
        parse_model_routes({"models": [{**entry, "timeout_seconds": value}]})


async def test_each_route_gets_its_own_deadline_and_others_keep_the_global_one() -> None:
    service, ollama, _ = make(StubDb(dict(OPTED_IN)), deadline=60.0)
    seen: list[float] = []
    original = ollama.complete

    async def spy(request: ProviderRequest, *, time_left: float) -> ProviderResult:
        seen.append(time_left)
        result: ProviderResult = await original(request, time_left=time_left)
        return result

    ollama.complete = spy
    await service.chat(user(), cmd("local"), request_id="r1")
    await service.chat(user(), cmd("quality"), request_id="r2")
    assert seen[0] == pytest.approx(60.0, abs=0.5)  # unchanged: the global deadline
    assert seen[1] == pytest.approx(120.0, abs=0.5)  # Qwen's own
    assert service.deadline_for(LOCAL) == 60.0
    assert service.deadline_for(QUALITY) == 120.0


async def test_a_provider_ignoring_its_deadline_is_cancelled_by_the_backstop() -> None:
    hanging = Hanging()
    db = StubDb()
    service, _, _ = make(db, hanging)
    with pytest.raises(errors.ProviderTimeoutResponseError) as exc:
        await asyncio.wait_for(service.chat(user(), cmd("brief"), request_id="r1"), timeout=10)
    assert hanging.cancelled.is_set()  # the underlying call was cancelled, not abandoned
    assert exc.value.code == "provider_timeout"
    assert len(hanging.calls) == 1  # an ambiguous timeout is never retried
    assert [(r["status"], r["error_class"]) for r in db.rows] == [("failed", "provider_timeout")]


async def test_after_a_timeout_the_next_request_succeeds() -> None:
    hanging = Hanging()
    service, _, _ = make(StubDb(), hanging)
    with pytest.raises(errors.ProviderTimeoutResponseError):
        await service.chat(user(), cmd("brief"), request_id="r1")
    service.providers["ollama"] = Ollama()  # the server recovers
    outcome = await service.chat(user(), cmd("brief"), request_id="r2")
    assert outcome.result.content.startswith("FAKE:")
    assert not service._slots.locked()  # the process slot came back too


# ================================================================== quality admission


async def test_standard_routes_never_touch_the_quality_limiter() -> None:
    adm = Admission(refuse=QualityLimiterUnavailable())  # even with Redis down
    service, ollama, _ = make(StubDb(), admission=adm)
    await service.chat(user(), cmd("local"), request_id="r1")
    assert len(ollama.calls) == 1
    assert adm.acquired == []


async def test_a_quality_request_takes_a_lease_of_its_deadline_plus_margin_and_returns_it() -> None:
    principal = user()
    service, ollama, adm = make(StubDb(dict(OPTED_IN)))
    await service.chat(principal, cmd("quality"), request_id="r1")
    assert adm.acquired == [(principal.tenant_id, 120.0 + LEASE_MARGIN_SECONDS)]
    assert adm.in_flight == 0
    assert ollama.calls[0].think is False


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (ProviderRejectedError(http_status=404), errors.ProviderFailedError),
        (ProviderTimeoutError(), errors.ProviderTimeoutResponseError),
        (RuntimeError("bug"), RuntimeError),
    ],
    ids=["provider-error", "timeout", "unexpected-exception"],
)
async def test_the_permit_is_released_on_every_failure(step: Exception, expected: type) -> None:
    class Failing(Ollama):
        async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
            self.calls.append(request)
            raise step

    service, ollama, adm = make(StubDb(dict(OPTED_IN)), Failing())
    with pytest.raises(expected):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert len(adm.acquired) == 1
    assert adm.in_flight == 0
    assert [c.model for c in ollama.calls] == ["qwen3:14b"]  # never a fallback to llama


async def test_the_permit_is_released_when_the_client_request_is_cancelled() -> None:
    hanging = Hanging()
    service, _, adm = make(StubDb(dict(OPTED_IN)), hanging)
    task = asyncio.create_task(service.chat(user(), cmd("quality"), request_id="r1"))
    await asyncio.wait_for(hanging.started.wait(), timeout=5)
    assert adm.in_flight == 1
    task.cancel()  # e.g. the client disconnected and the server cancelled the handler
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hanging.cancelled.is_set()
    assert adm.in_flight == 0
    assert not service._slots.locked()


@pytest.mark.parametrize(
    ("refusal", "error", "code", "status", "retry_after"),
    [
        (QualityConcurrencyLimited(), errors.QualityConcurrencyLimitedError,
         "quality_concurrency_limited", 429, 2),
        (QualityQuotaExceeded(3600), errors.QualityQuotaExceededError, "quality_quota_exceeded",
         429, 3600),
        (QualityLimiterUnavailable(), errors.QualityLimiterUnavailableError,
         "quality_limiter_unavailable", 503, 5),
    ],
)  # fmt: skip
async def test_refusals_are_sanitized_and_send_nothing(
    refusal: Exception, error: type, code: str, status: int, retry_after: int
) -> None:
    db = StubDb(dict(OPTED_IN))
    service, ollama, _ = make(db, admission=Admission(refuse=refusal))
    with pytest.raises(error) as exc:
        await service.chat(user(), cmd("quality"), request_id="r1")
    err: Any = exc.value
    assert (err.code, err.status, err.retry_after) == (code, status, retry_after)
    assert ollama.calls == []  # never sent, and never answered by llama instead
    assert db.rows == []


async def test_without_a_limiter_quality_routes_fail_closed() -> None:
    service, ollama, _ = make(StubDb(dict(OPTED_IN)), admission=None)
    with pytest.raises(errors.QualityLimiterUnavailableError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert ollama.calls == []
    await service.chat(user(), cmd("local"), request_id="r2")  # standard routes unaffected
    assert len(ollama.calls) == 1


async def test_the_opt_in_is_checked_before_any_permit_or_quota_is_taken() -> None:
    service, ollama, adm = make(StubDb({}))  # not opted in
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert adm.acquired == []
    assert ollama.calls == []


async def test_permits_are_taken_per_workspace() -> None:
    a, b = user(), user()
    service, _, adm = make(StubDb(dict(OPTED_IN)))
    await service.chat(a, cmd("quality"), request_id="r1")
    await service.chat(b, cmd("quality"), request_id="r2")
    assert [t for t, _ in adm.acquired] == [a.tenant_id, b.tenant_id]
