"""GatewayService rules with an in-memory database stub and scripted providers (no I/O).

The stub records every usage row and serves the tenant settings, so these tests pin the order of
checks, the single permitted retry, the deadline and what gets recorded.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest

from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantContext, TenantDatabase
from nexus.modules.gateway import errors
from nexus.modules.gateway.model_routes import ModelRoute, ModelRoutes
from nexus.modules.gateway.providers.base import (
    ChatMessage,
    ChatProvider,
    ProviderAuthError,
    ProviderError,
    ProviderMalformedResponseError,
    ProviderNotSentError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderRequest,
    ProviderResult,
    ProviderTimeoutError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.service import (
    EXTERNAL_INFERENCE_SETTING,
    ChatCommand,
    GatewayService,
)

PROMPT = "summarize the quarterly numbers please"
ROUTES = ModelRoutes(
    (
        ModelRoute("echo", "fake", "echo", 8, None),
        ModelRoute("fast", "groq", "vendor/fast-model", 100, None, temperature=True),
        ModelRoute("general", "gemini", "vendor/general-model", 100, None, "max_tokens"),
    )
)
OPTED_IN = {EXTERNAL_INFERENCE_SETTING: True}


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class StubDb:
    """Stands in for TenantDatabase: one settings value, a list of inserted usage rows."""

    def __init__(self, settings: Any = None) -> None:
        self.settings: Any = {} if settings is None else settings
        self.rows: list[dict[str, Any]] = []
        self.contexts: list[TenantContext] = []
        self.settings_reads = 0

    @asynccontextmanager
    async def scoped(self, ctx: TenantContext) -> AsyncIterator[StubDb]:
        self.contexts.append(ctx)
        yield self

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        if str(statement).startswith("INSERT INTO llm_usage_events"):
            self.rows.append(dict(params))
            return _Result(None)
        self.settings_reads += 1
        return _Result(self.settings)


class ExternalStub(FakeProvider):
    """A scripted provider that counts as external (what Groq and Gemini are)."""

    external = True

    def __init__(self, name: str, script: Any = ()) -> None:
        super().__init__(script)
        self.name = name


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def user() -> Principal:
    return Principal.for_user_session(
        tenant_id=uuid.uuid4(), user_id=uuid.uuid4(), membership_id=uuid.uuid4(),
        session_id=uuid.uuid4(), role="developer", role_rank=60,
        role_permissions={"gateway:use"},
    )  # fmt: skip


def api_key() -> Principal:
    return Principal.for_api_key(
        tenant_id=uuid.uuid4(), api_key_id=uuid.uuid4(), role="developer", role_rank=60,
        role_permissions={"gateway:use"},
    )  # fmt: skip


def make(
    db: StubDb, providers: dict[str, ChatProvider] | None = None, *, clock: Clock | None = None,
    deadline: float = 60.0, max_concurrent: int = 4,
) -> GatewayService:  # fmt: skip
    clock = clock or Clock()
    return GatewayService(
        cast(TenantDatabase, db), ROUTES,
        providers if providers is not None else {"fake": FakeProvider()},
        deadline_seconds=deadline, max_concurrent=max_concurrent,
        clock=clock, sleep=clock.sleep, backoff=lambda: 0.2,
    )  # fmt: skip


def cmd(model: str = "echo", **kw: Any) -> ChatCommand:
    return ChatCommand(model=model, messages=[ChatMessage("user", PROMPT)], **kw)


# ------------------------------------------------------------------ success and recording


async def test_success_records_one_row_without_content() -> None:
    db, fake, who = StubDb(), FakeProvider(), user()
    outcome = await make(db, {"fake": fake}).chat(who, cmd(), request_id="req-1")
    assert outcome.result.content == "FAKE: summarize the quarterly numbers please"
    assert outcome.request_id == "req-1"
    assert outcome.route.alias == "echo"
    (row,) = db.rows
    assert row["id"] == outcome.id
    expected = {
        "tenant_id": who.tenant_id, "request_id": "req-1", "attempt_no": 1, "actor_type": "user",
        "user_id": who.user_id, "api_key_id": None, "model_alias": "echo", "provider": "fake",
        "provider_model": "echo", "external": False, "status": "succeeded", "error_class": None,
        "usage_source": "provider_reported", "input_tokens": 5, "output_tokens": 5,
        "finish_reason": "stop", "max_output_tokens": 8,
    }  # fmt: skip
    assert {k: row[k] for k in expected} == expected
    # No field of the row can carry the prompt or the answer.
    assert all(PROMPT not in str(v) and "FAKE:" not in str(v) for v in row.values())
    assert db.contexts[-1].tenant_id == who.tenant_id
    # A non-external route never needs the privacy setting.
    assert db.settings_reads == 0


async def test_api_key_principal_is_recorded_as_such() -> None:
    db, who = StubDb(), api_key()
    await make(db).chat(who, cmd(), request_id="r")
    row = db.rows[0]
    assert (row["actor_type"], row["user_id"], row["api_key_id"]) == (
        "api_key", None, who.api_key_id,
    )  # fmt: skip


async def test_output_cap_is_clamped_to_the_route() -> None:
    db, fake = StubDb(), FakeProvider()
    service = make(db, {"fake": fake})
    await service.chat(user(), cmd(max_output_tokens=3), request_id="a")
    await service.chat(user(), cmd(max_output_tokens=10_000), request_id="b")
    await service.chat(user(), cmd(), request_id="c")
    assert [c.max_output_tokens for c in fake.calls] == [3, 8, 8]
    assert [r["max_output_tokens"] for r in db.rows] == [3, 8, 8]
    assert db.rows[0]["finish_reason"] == "length"


async def test_missing_usage_is_recorded_as_unavailable() -> None:
    db = StubDb()
    fake = FakeProvider([ProviderResult("ok", "stop", None, None)])
    outcome = await make(db, {"fake": fake}).chat(user(), cmd(), request_id="r")
    assert outcome.result.input_tokens is None
    row = db.rows[0]
    assert (row["usage_source"], row["input_tokens"], row["output_tokens"]) == (
        "unavailable", None, None,
    )  # fmt: skip


# ------------------------------------------------------------------ checks before any call


async def test_unknown_alias_and_unsupported_temperature() -> None:
    db, fake = StubDb(), FakeProvider()
    service = make(db, {"fake": fake})
    with pytest.raises(errors.ModelNotFoundError):
        await service.chat(user(), cmd("nope"), request_id="r")
    with pytest.raises(errors.TemperatureNotSupportedError):
        await service.chat(user(), cmd(temperature=0.2), request_id="r")
    assert fake.calls == []
    assert db.rows == []


@pytest.mark.parametrize(
    "settings",
    [{}, {EXTERNAL_INFERENCE_SETTING: False}, {EXTERNAL_INFERENCE_SETTING: "true"},
     {EXTERNAL_INFERENCE_SETTING: 1}, {EXTERNAL_INFERENCE_SETTING: None},
     {EXTERNAL_INFERENCE_SETTING: {"enabled": True}}, {"llm": {EXTERNAL_INFERENCE_SETTING: True}},
     {"EXTERNAL_INFERENCE_ENABLED": True}, "true", []],
)  # fmt: skip
async def test_local_only_workspace_never_reaches_an_external_provider(settings: Any) -> None:
    db = StubDb()
    db.settings = settings  # including values that are not an object
    groq, gemini = ExternalStub("groq"), ExternalStub("gemini")
    service = make(db, {"groq": groq, "gemini": gemini, "fake": FakeProvider()})
    for alias in ("fast", "general"):
        with pytest.raises(errors.ExternalInferenceNotEnabledError) as exc:
            await service.chat(user(), cmd(alias), request_id="r")
        assert (exc.value.status, exc.value.code) == (403, "external_inference_not_enabled")
    assert groq.calls == []
    assert gemini.calls == []
    assert db.rows == []  # nothing was attempted, so there is nothing to record
    # The offline provider still works in a local-only workspace.
    assert (await service.chat(user(), cmd("echo"), request_id="r")).result.content


@pytest.mark.parametrize("provider", ["mystery", "ollama2", "Ollama", "local", "openai"])
async def test_an_unknown_provider_cannot_bypass_the_opt_in(provider: str) -> None:
    """A provider nobody classified is external. Even if its adapter claims to be local and it
    is fully wired, a local-only workspace never reaches it."""
    stub = FakeProvider()  # an adapter object that says external = False
    assert stub.external is False
    routes = ModelRoutes((ModelRoute("new", provider, "some-model", 50, None),))
    db, clock = StubDb(), Clock()
    service = GatewayService(
        cast(TenantDatabase, db), routes, {provider: stub},
        deadline_seconds=60.0, max_concurrent=4, clock=clock, sleep=clock.sleep,
    )  # fmt: skip
    with pytest.raises(errors.ExternalInferenceNotEnabledError):
        await service.chat(user(), cmd("new"), request_id="r")
    assert stub.calls == []
    assert db.rows == []
    assert [(m.route.external, m.available) for m in await service.list_models(user())] == [
        (True, False),
    ]  # fmt: skip
    # With the workspace opt-in it is usable, and the usage row marks it external.
    db.settings = dict(OPTED_IN)
    await service.chat(user(), cmd("new"), request_id="r")
    assert len(stub.calls) == 1
    assert db.rows[0]["external"] is True


async def test_opt_in_is_read_on_every_request() -> None:
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq")
    service = make(db, {"groq": groq})
    await service.chat(user(), cmd("fast", temperature=0.3), request_id="r1")
    assert len(groq.calls) == 1
    assert groq.calls[0].temperature == 0.3
    assert db.rows[0]["external"] is True
    db.settings = {}  # an admin switches it off: the very next request is refused
    with pytest.raises(errors.ExternalInferenceNotEnabledError):
        await service.chat(user(), cmd("fast"), request_id="r2")
    assert len(groq.calls) == 1
    assert db.settings_reads == 2


async def test_provider_without_a_key_is_not_configured() -> None:
    db = StubDb(dict(OPTED_IN))
    with pytest.raises(errors.ProviderNotConfiguredError) as exc:
        await make(db, {"fake": FakeProvider()}).chat(user(), cmd("fast"), request_id="r")
    assert exc.value.status == 503
    assert db.rows == []
    # Privacy is checked first: a local-only workspace learns nothing about configuration.
    with pytest.raises(errors.ExternalInferenceNotEnabledError):
        await make(StubDb(), {"fake": FakeProvider()}).chat(user(), cmd("fast"), request_id="r")


async def test_the_route_decides_the_request_sent_to_the_provider() -> None:
    db, gemini = StubDb(dict(OPTED_IN)), ExternalStub("gemini")
    await make(db, {"gemini": gemini}).chat(user(), cmd("general"), request_id="r")
    (call,) = gemini.calls
    assert (call.model, call.output_cap_param, call.max_output_tokens, call.temperature) == (
        "vendor/general-model", "max_tokens", 100, None,
    )  # fmt: skip


# ------------------------------------------------------------------ retries


async def test_one_retry_only_when_the_request_was_never_sent() -> None:
    db, clock = StubDb(dict(OPTED_IN)), Clock()
    groq = ExternalStub("groq", [ProviderNotSentError(), None])
    outcome = await make(db, {"groq": groq}, clock=clock).chat(user(), cmd("fast"), request_id="r")
    assert outcome.result.content.startswith("FAKE:")
    assert len(groq.calls) == 2
    assert clock.sleeps == [0.2]
    assert [(r["attempt_no"], r["status"], r["error_class"]) for r in db.rows] == [
        (1, "not_sent", "not_sent"), (2, "succeeded", None),
    ]  # fmt: skip
    assert db.rows[0]["http_status"] is None
    assert db.rows[0]["usage_source"] == "unavailable"


async def test_at_most_one_retry() -> None:
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderNotSentError(), ProviderNotSentError(), None])
    with pytest.raises(errors.ProviderUnreachableError) as exc:
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert (exc.value.status, exc.value.code) == (502, "provider_unreachable")
    assert len(groq.calls) == 2
    assert [r["status"] for r in db.rows] == ["not_sent", "not_sent"]


@pytest.mark.parametrize(
    ("failure", "error", "status", "code"),
    [
        (ProviderTimeoutError(), errors.ProviderTimeoutResponseError, 504, "provider_timeout"),
        (ProviderTransportError(), errors.ProviderFailedError, 502, "provider_error"),
        (ProviderUnavailableError(http_status=500), errors.ProviderFailedError, 502,
         "provider_error"),
        (ProviderUnavailableError(http_status=503), errors.ProviderFailedError, 502,
         "provider_error"),
        (ProviderRejectedError(http_status=400), errors.ProviderFailedError, 502, "provider_error"),
        (ProviderAuthError(http_status=401), errors.ProviderFailedError, 502, "provider_error"),
        (ProviderMalformedResponseError(http_status=200), errors.ProviderFailedError, 502,
         "provider_error"),
        (ProviderRateLimitedError(http_status=429, retry_after=7),
         errors.ProviderRateLimitedResponseError, 429, "provider_rate_limited"),
    ],
)  # fmt: skip
async def test_ambiguous_and_answered_failures_are_never_retried(
    failure: ProviderError, error: type[errors.GatewayError], status: int, code: str
) -> None:
    db, clock = StubDb(dict(OPTED_IN)), Clock()
    groq = ExternalStub("groq", [failure, None])
    with pytest.raises(error) as exc:
        await make(db, {"groq": groq}, clock=clock).chat(user(), cmd("fast"), request_id="r")
    assert type(exc.value) is error
    assert (exc.value.status, exc.value.code) == (status, code)
    assert len(groq.calls) == 1
    assert clock.sleeps == []
    (row,) = db.rows
    assert (row["status"], row["error_class"], row["http_status"]) == (
        "failed", failure.error_class, failure.http_status,
    )  # fmt: skip
    assert exc.value.__cause__ is None


async def test_429_passes_retry_after_through() -> None:
    db = StubDb(dict(OPTED_IN))
    for retry_after in (7, None):
        failure = ProviderRateLimitedError(http_status=429, retry_after=retry_after)
        groq = ExternalStub("groq", [failure])
        with pytest.raises(errors.ProviderRateLimitedResponseError) as exc:
            await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
        assert exc.value.retry_after == retry_after


async def test_no_fallback_to_another_provider() -> None:
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderUnavailableError(http_status=503)])
    gemini, fake = ExternalStub("gemini"), FakeProvider()
    service = make(db, {"groq": groq, "gemini": gemini, "fake": fake})
    with pytest.raises(errors.ProviderFailedError):
        await service.chat(user(), cmd("fast"), request_id="r")
    assert gemini.calls == []
    assert fake.calls == []


# ------------------------------------------------------------------ deadline and capacity


async def test_total_deadline_covers_the_retry() -> None:
    db, clock = StubDb(dict(OPTED_IN)), Clock()
    seen: list[float] = []

    class Slow(ExternalStub):
        async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
            seen.append(time_left)
            clock.now += 40  # each attempt burns 40 s
            return await super().complete(request, time_left=time_left)

    groq = Slow("groq", [ProviderNotSentError(), None])
    await make(db, {"groq": groq}, clock=clock).chat(user(), cmd("fast"), request_id="r")
    assert seen == [60.0, pytest.approx(19.8)]  # the second attempt only gets what is left
    assert db.rows[0]["latency_ms"] == 40_000


async def test_no_retry_when_the_deadline_has_no_room_for_it() -> None:
    clock = Clock()

    class Slower(ExternalStub):
        async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
            clock.now += 59.9
            return await super().complete(request, time_left=time_left)

    late = Slower("groq", [ProviderNotSentError(), None])
    with pytest.raises(errors.ProviderUnreachableError):
        await make(StubDb(dict(OPTED_IN)), {"groq": late}, clock=clock).chat(
            user(), cmd("fast"), request_id="r"
        )
    assert len(late.calls) == 1
    assert clock.sleeps == []


async def test_saturation_refuses_instead_of_queueing() -> None:
    db = StubDb()
    release, entered = asyncio.Event(), asyncio.Event()

    class Blocking(FakeProvider):
        async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
            entered.set()
            await release.wait()
            return await super().complete(request, time_left=time_left)

    service = make(db, {"fake": Blocking()}, max_concurrent=1)
    first = asyncio.create_task(service.chat(user(), cmd(), request_id="a"))
    await entered.wait()
    with pytest.raises(errors.GatewaySaturatedError) as exc:
        await service.chat(user(), cmd(), request_id="b")
    assert (exc.value.status, exc.value.retry_after) == (503, 1)
    release.set()
    assert (await first).result.content
    assert (await service.chat(user(), cmd(), request_id="c")).result.content  # slot is free again


async def test_unexpected_failure_is_recorded_then_raised() -> None:
    db = StubDb()

    class Broken(FakeProvider):
        async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        await make(db, {"fake": Broken()}).chat(user(), cmd(), request_id="r")
    assert [(r["status"], r["error_class"]) for r in db.rows] == [("failed", "internal_error")]


# ------------------------------------------------------------------ model listing


async def test_models_list_reflects_opt_in_and_configuration() -> None:
    providers: dict[str, ChatProvider] = {"groq": ExternalStub("groq"), "fake": FakeProvider()}
    local = await make(StubDb(), providers).list_models(user())
    assert [(m.route.alias, m.available) for m in local] == [
        ("echo", True), ("fast", False), ("general", False),
    ]  # fmt: skip
    opted = await make(StubDb(dict(OPTED_IN)), providers).list_models(user())
    assert [(m.route.alias, m.available) for m in opted] == [
        ("echo", True), ("fast", True), ("general", False),  # gemini has no key
    ]  # fmt: skip
