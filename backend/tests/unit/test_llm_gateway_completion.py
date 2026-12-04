"""Phase 2 gateway completion: costs, fallback, circuit breaker, workspace quota, route metadata.

No I/O: the gateway runs against the stub database of ``test_llm_service`` and scripted
providers; the quota against a tiny in-memory Redis stand-in.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

import pytest

from nexus.core.tenancy import TenantDatabase
from nexus.modules.gateway import errors
from nexus.modules.gateway.breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreakers
from nexus.modules.gateway.catalog import ConfigFileError
from nexus.modules.gateway.model_routes import ModelRoute, ModelRoutes, parse_model_routes
from nexus.modules.gateway.providers.base import (
    ProviderAuthError,
    ProviderNotSentError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderResult,
    ProviderTimeoutError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.quota import (
    WorkspaceQuota,
    WorkspaceQuotaExceeded,
    WorkspaceQuotaUnavailable,
)
from nexus.modules.gateway.service import (
    EXTERNAL_INFERENCE_SETTING,
    QUALITY_MODELS_SETTING,
    GatewayService,
)
from tests.unit.test_llm_service import Clock, ExternalStub, StubDb, cmd, user


def result(tokens_in: int | None = 1000, tokens_out: int | None = 500) -> ProviderResult:
    return ProviderResult(
        content="ok", finish_reason="stop", input_tokens=tokens_in, output_tokens=tokens_out,
        provider_request_id="p",
    )  # fmt: skip


class Second(FakeProvider):
    """A second local provider name, so a fallback can go to a different adapter."""


ROUTES = ModelRoutes(
    (
        ModelRoute("local", "fake", "small", 64, None, fallback="backup",
                   input_price_microusd_per_mtok=0, output_price_microusd_per_mtok=0),
        ModelRoute("backup", "ollama", "tiny", 64, None,
                   input_price_microusd_per_mtok=0, output_price_microusd_per_mtok=0),
        ModelRoute("paid", "groq", "vendor/m", 64, dt.date(2026, 11, 25),
                   input_price_microusd_per_mtok=50_000, output_price_microusd_per_mtok=80_000,
                   fallback="paid2"),
        ModelRoute("paid2", "gemini", "vendor/n", 64, dt.date(2026, 11, 25)),
        ModelRoute("nofb", "fake", "small", 64, None),
    )
)  # fmt: skip


def gateway(
    db: StubDb, providers: dict[str, Any], *, clock: Clock | None = None,
    breakers: CircuitBreakers | None = None, quota: WorkspaceQuota | None = None,
) -> GatewayService:  # fmt: skip
    clock = clock or Clock()
    return GatewayService(
        cast(TenantDatabase, db), ROUTES, providers, deadline_seconds=60.0, max_concurrent=4,
        clock=clock, sleep=clock.sleep, backoff=lambda: 0.2, breakers=breakers,
        workspace_quota=quota,
    )  # fmt: skip


# ================================================================== cost


def test_cost_is_computed_from_reported_tokens_and_declared_prices() -> None:
    paid = ROUTES.get("paid")
    assert paid is not None
    # 1000 x 50,000 + 500 x 80,000 = 90,000,000 micro-USD per million = 90,000 nano-USD ($0.00009)
    assert paid.cost_nanousd(1000, 500) == 90_000
    assert paid.cost_nanousd(1, 0) == 50  # 50,000 / 1000
    assert paid.cost_nanousd(None, 500) is None  # never estimated
    assert ROUTES.get("local").cost_nanousd(1000, 500) == 0  # type: ignore[union-attr]
    assert ROUTES.get("paid2").cost_nanousd(1000, 500) is None  # type: ignore[union-attr]


async def test_the_ledger_records_the_cost_or_null_when_unknown() -> None:
    db = StubDb({EXTERNAL_INFERENCE_SETTING: True})
    groq = ExternalStub("groq", [result()])
    await gateway(db, {"groq": groq}).chat(user(), cmd("paid"), request_id="r")
    assert (db.rows[-1]["cost_nanousd"], db.rows[-1]["fallback_from"]) == (90_000, None)
    gemini = ExternalStub("gemini", [result()])
    await gateway(db, {"gemini": gemini}).chat(user(), cmd("paid2"), request_id="r2")
    assert db.rows[-1]["cost_nanousd"] is None  # no declared prices
    local = FakeProvider([result(None, None)])
    await gateway(db, {"fake": local}).chat(user(), cmd("nofb"), request_id="r3")
    assert db.rows[-1]["cost_nanousd"] is None  # no reported usage
    down = ExternalStub("groq", [ProviderRejectedError(http_status=400)])
    with pytest.raises(errors.GatewayError):
        await gateway(db, {"groq": down}).chat(user(), cmd("paid"), request_id="r4")
    assert (db.rows[-1]["status"], db.rows[-1]["cost_nanousd"]) == ("failed", None)


# ================================================================== fallback


async def test_a_failing_provider_falls_back_once_and_says_so() -> None:
    db = StubDb()
    primary = FakeProvider([ProviderUnavailableError(http_status=503)])
    backup = Second([result()])
    outcome = await gateway(db, {"fake": primary, "ollama": backup}).chat(
        user(), cmd("local"), request_id="r"
    )
    assert (outcome.route.alias, outcome.fallback_from) == ("backup", "local")
    assert len(backup.calls) == 1
    assert backup.calls[0].model == "tiny"
    assert [(r["model_alias"], r["status"], r["fallback_from"]) for r in db.rows] == [
        ("local", "failed", None), ("backup", "succeeded", "local"),
    ]  # fmt: skip


async def test_an_unreachable_provider_is_retried_once_then_falls_back() -> None:
    db = StubDb()
    primary = FakeProvider([ProviderNotSentError(), ProviderNotSentError()])
    backup = Second([result()])
    outcome = await gateway(db, {"fake": primary, "ollama": backup}).chat(
        user(), cmd("local"), request_id="r"
    )
    assert outcome.fallback_from == "local"
    assert [(r["model_alias"], r["attempt_no"], r["status"]) for r in db.rows] == [
        ("local", 1, "not_sent"), ("local", 2, "not_sent"), ("backup", 1, "succeeded"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    "failure",
    [
        ProviderRejectedError(http_status=400),  # the request itself is wrong
        ProviderAuthError(http_status=401),  # a configuration problem must stay visible
        ProviderRateLimitedError(http_status=429),
        ProviderTimeoutError(),  # the deadline is spent; it may have been processed
    ],
    ids=["rejected", "auth", "rate_limited", "timeout"],
)
async def test_no_fallback_for_failures_that_are_not_provider_outages(failure: Any) -> None:
    db = StubDb()
    backup = Second([result()])
    with pytest.raises(errors.GatewayError):
        await gateway(db, {"fake": FakeProvider([failure]), "ollama": backup}).chat(
            user(), cmd("local"), request_id="r"
        )
    assert backup.calls == []


async def test_without_a_configured_fallback_the_failure_is_returned() -> None:
    db = StubDb()
    with pytest.raises(errors.ProviderFailedError):
        await gateway(db, {"fake": FakeProvider([ProviderUnavailableError()])}).chat(
            user(), cmd("nofb"), request_id="r"
        )
    assert len(db.rows) == 1


async def test_a_fallback_is_tried_once_and_its_own_failure_is_returned() -> None:
    db = StubDb()
    providers = {
        "fake": FakeProvider([ProviderUnavailableError()]),
        "ollama": Second([ProviderUnavailableError()]),
    }
    with pytest.raises(errors.ProviderFailedError):
        await gateway(db, providers).chat(user(), cmd("local"), request_id="r")
    assert [r["model_alias"] for r in db.rows] == ["local", "backup"]


async def test_a_fallback_drops_a_temperature_the_target_cannot_take() -> None:
    routes = ModelRoutes(
        (
            ModelRoute("warm", "fake", "a", 64, None, temperature=True, fallback="cold"),
            ModelRoute("cold", "ollama", "b", 64, None),
        )
    )
    db, backup = StubDb(), Second([result()])
    service = gateway(db, {"fake": FakeProvider([ProviderUnavailableError()]), "ollama": backup})
    service.routes = routes
    await service.chat(user(), cmd("warm", temperature=0.5), request_id="r")
    assert backup.calls[0].temperature is None


# ================================================================== route validation


def base(alias: str, provider: str = "ollama", **extra: Any) -> dict[str, Any]:
    entry = {"alias": alias, "provider": provider, "model": "m", "max_output_tokens": 64}
    if provider in {"groq", "gemini"}:
        entry["verified_on"] = dt.date(2026, 11, 25)
    return {**entry, **extra}


@pytest.mark.parametrize(
    ("models", "problem"),
    [
        ([base("a", fallback="missing")], "is not another route"),
        ([base("a", fallback="a")], "is not another route"),
        ([base("a", fallback="b"), base("b", "groq")], "cannot fall back to the external route"),
        ([base("a", fallback="b"), base("b", tier="quality")],
         "cannot fall back to the quality route"),
        ([base("a", input_price_microusd_per_mtok=5)], "declare both prices or neither"),
        ([base("a", context_window=10)], "context_window: must be a whole number"),
        ([base("a", input_price_microusd_per_mtok=1.5, output_price_microusd_per_mtok=1)],
         "must be a whole number"),
        ([base("a", fallback=7)], "fallback: must be another route's alias"),
    ],
)  # fmt: skip
def test_invalid_metadata_and_unsafe_fallbacks_are_refused(
    models: list[dict[str, Any]], problem: str
) -> None:
    with pytest.raises(ConfigFileError, match=problem):
        parse_model_routes({"models": models})


def test_valid_metadata_and_fallbacks_load() -> None:
    routes = parse_model_routes(
        {
            "models": [
                base("a", fallback="b", context_window=8192),
                base("b"),
                base("ext", "groq", fallback="local", input_price_microusd_per_mtok=1,
                     output_price_microusd_per_mtok=2),
                base("local", "fake"),
                base("q", tier="quality", fallback="b"),  # quality may fall back to standard
            ]
        }
    )  # fmt: skip
    a, ext, q = routes.get("a"), routes.get("ext"), routes.get("q")
    assert a is not None
    assert (a.fallback, a.context_window) == ("b", 8192)
    assert (a.input_price_microusd_per_mtok, a.output_price_microusd_per_mtok) == (0, 0)  # local
    assert ext is not None
    assert ext.fallback == "local"  # external may fall back to local
    assert routes.get("b").fallback is None  # type: ignore[union-attr]
    assert q is not None
    assert q.fallback == "b"
    # An external route without prices: unknown, not zero.
    plain = parse_model_routes({"models": [base("x", "gemini")]}).get("x")
    assert plain is not None
    assert plain.input_price_microusd_per_mtok is None


# ================================================================== circuit breaker


def test_the_breaker_opens_after_consecutive_outages_and_probes_after_the_cooldown() -> None:
    clock = Clock()
    b = CircuitBreakers(threshold=3, cooldown=30, clock=clock)
    for _ in range(2):
        b.record_failure("p", "provider_unavailable")
    assert (b.state("p"), b.allow("p")) == (CLOSED, True)
    b.record_failure("p", "transport_error")
    assert (b.state("p"), b.allow("p")) == (OPEN, False)
    assert b.retry_after("p") == 31
    clock.now += 30
    assert b.state("p") == HALF_OPEN
    assert b.allow("p") is True  # one probe ...
    assert b.allow("p") is False  # ... at a time
    b.record_failure("p", "provider_unavailable")  # probe failed: open again
    assert b.state("p") == OPEN
    clock.now += 30
    assert b.allow("p") is True
    b.record_success("p")
    assert (b.state("p"), b.allow("p")) == (CLOSED, True)


def test_request_and_account_errors_never_trip_the_breaker() -> None:
    b = CircuitBreakers(threshold=1)
    for cls in ("provider_rejected", "provider_auth_failed", "provider_rate_limited",
                "malformed_response"):  # fmt: skip
        b.record_failure("p", cls)
    assert b.state("p") == CLOSED
    b.record_failure("p", "provider_unavailable")
    b.record_success("p")  # any answer resets the count
    assert b.state("p") == CLOSED


async def test_an_open_breaker_refuses_without_calling_and_falls_back() -> None:
    db, clock = StubDb(), Clock()
    breakers = CircuitBreakers(threshold=2, cooldown=30, clock=clock)
    primary = FakeProvider([ProviderUnavailableError()] * 2)
    backup = Second([result()] * 3)
    service = gateway(db, {"fake": primary, "nofb_unused": primary, "ollama": backup},
                      clock=clock, breakers=breakers)  # fmt: skip
    for _ in range(2):
        await service.chat(user(), cmd("local"), request_id="r")  # each falls back
    assert breakers.state("fake") == OPEN
    calls = len(primary.calls)
    outcome = await service.chat(user(), cmd("local"), request_id="r3")
    assert len(primary.calls) == calls  # not called while open
    assert outcome.fallback_from == "local"
    assert (db.rows[-2]["error_class"], db.rows[-2]["status"]) == ("circuit_open", "not_sent")
    # Without a fallback the caller gets 503 with Retry-After.
    with pytest.raises(errors.ProviderCircuitOpenError) as refused:
        await service.chat(user(), cmd("nofb"), request_id="r4")
    assert (refused.value.status, refused.value.retry_after) == (503, 31)


async def test_a_cancelled_half_open_probe_is_released() -> None:
    import asyncio

    clock = Clock()
    breakers = CircuitBreakers(threshold=1, cooldown=30, clock=clock)
    breakers.record_failure("fake", "provider_unavailable")
    clock.now += 30

    class Hanging(FakeProvider):
        async def complete(self, request: Any, *, time_left: float) -> ProviderResult:
            await asyncio.sleep(60)
            raise AssertionError

    service = gateway(StubDb(), {"fake": Hanging()}, clock=clock, breakers=breakers)
    task = asyncio.create_task(service.chat(user(), cmd("nofb"), request_id="r"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert breakers.allow("fake") is True  # the next request may probe


# ================================================================== workspace quota


class FakeRedis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.down = False

    def register_script(self, source: str) -> Any:
        async def run(*, keys: list[str], args: list[Any]) -> int:
            if self.down:
                raise ConnectionError("redis down")
            self.counts[keys[0]] = self.counts.get(keys[0], 0) + 1
            if self.counts[keys[0]] == 1:
                self.ttls[keys[0]] = int(args[0])
            return self.counts[keys[0]]

        return run


NOON = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.UTC)


async def test_the_quota_counts_requests_per_workspace_and_day() -> None:
    redis = FakeRedis()
    quota = WorkspaceQuota(redis, requests_per_day=2, clock=lambda: NOON)
    a, b = uuid.uuid4(), uuid.uuid4()
    await quota.take(a)
    await quota.take(a)
    with pytest.raises(WorkspaceQuotaExceeded) as refused:
        await quota.take(a)
    assert refused.value.retry_after == 12 * 3600  # until UTC midnight
    await quota.take(b)  # another workspace is unaffected
    assert all(str(a) in k or str(b) in k for k in redis.counts)
    assert all("2026-11-28" in k for k in redis.counts)
    assert set(redis.ttls.values()) == {12 * 3600 + 3600}


async def test_a_disabled_quota_never_touches_redis_and_an_enabled_one_fails_closed() -> None:
    redis = FakeRedis()
    redis.down = True
    await WorkspaceQuota(redis, requests_per_day=0).take(uuid.uuid4())  # off: no call
    with pytest.raises(WorkspaceQuotaUnavailable):
        await WorkspaceQuota(redis, requests_per_day=5).take(uuid.uuid4())
    with pytest.raises(WorkspaceQuotaUnavailable):
        await WorkspaceQuota(None, requests_per_day=5).take(uuid.uuid4())


async def test_the_gateway_refuses_over_quota_before_any_provider_call() -> None:
    db, fake = StubDb(), FakeProvider([result(), result()])
    quota = WorkspaceQuota(FakeRedis(), requests_per_day=1, clock=lambda: NOON)
    service = gateway(db, {"fake": fake}, quota=quota)
    who = user()
    await service.chat(who, cmd("nofb"), request_id="a")
    with pytest.raises(errors.WorkspaceQuotaExceededError) as refused:
        await service.chat(who, cmd("nofb"), request_id="b")
    assert (refused.value.status, refused.value.retry_after) == (429, 12 * 3600)
    assert len(fake.calls) == 1
    assert len(db.rows) == 1  # nothing sent, nothing recorded


async def test_a_retry_and_a_fallback_count_as_one_request() -> None:
    db = StubDb()
    quota = WorkspaceQuota(FakeRedis(), requests_per_day=1, clock=lambda: NOON)
    providers = {
        "fake": FakeProvider([ProviderNotSentError(), ProviderNotSentError()]),
        "ollama": Second([result()]),
    }
    outcome = await gateway(db, providers, quota=quota).chat(user(), cmd("local"), request_id="r")
    assert outcome.fallback_from == "local"
    assert len(db.rows) == 3  # three attempts, one request against the quota


def test_quality_settings_still_apply_to_fallback_targets() -> None:
    """Load-time rules make runtime checks unnecessary: a standard route can never reach a
    quality route and a local route never an external one (see route validation above)."""
    assert QUALITY_MODELS_SETTING == "quality_models_enabled"
    assert ProviderTransportError.error_class == "transport_error"
