"""G2.12: model tiers, the quality-model opt-in, default-model safety and RAG routing (no I/O).

The default answer model stays a standard route (llama3.2:3b); a ``tier = "quality"`` route
(qwen3:14b) is used only when a request names it AND the workspace has opted in.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any

import pytest

from nexus.core.config import ConfigurationError
from nexus.modules.gateway import errors
from nexus.modules.gateway.model_routes import (
    TIER_QUALITY,
    TIER_STANDARD,
    ModelRoute,
    ModelRoutes,
    load_model_routes_file,
    parse_model_routes,
)
from nexus.modules.gateway.providers.base import ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.service import (
    EXTERNAL_INFERENCE_SETTING,
    QUALITY_MODELS_SETTING,
    ChatOutcome,
    GatewayService,
)
from nexus.modules.rag.service import RagQuery, RagService
from tests.unit.test_llm_model_routes import EXAMPLE
from tests.unit.test_llm_service import Clock, StubDb, api_key, cmd, user
from tests.unit.test_rag_units import Retriever, chunk

LOCAL = ModelRoute("local", "ollama", "llama3.2:3b", 512, None, temperature=True)
QUALITY = ModelRoute(
    "quality", "ollama", "qwen3:14b", 512, None, temperature=True, think=False, tier=TIER_QUALITY
)
ROUTES = ModelRoutes((LOCAL, QUALITY))
OPTED_IN = {QUALITY_MODELS_SETTING: True}


class Ollama(FakeProvider):
    """Records requests like FakeProvider; stands in for the one local Ollama provider."""

    name = "ollama"


class Admission:
    """In-memory stand-in for QualityAdmission (G2.13): admits everything, counts permits."""

    def __init__(self) -> None:
        self.acquired: list[Any] = []
        self.released: list[Any] = []

    async def acquire(self, tenant_id: uuid.UUID, *, lease_seconds: float) -> Any:
        permit = (tenant_id, len(self.acquired))
        self.acquired.append(permit)
        return permit

    async def release(self, permit: Any) -> None:
        self.released.append(permit)


def make(db: StubDb, provider: Any = None) -> tuple[GatewayService, Any]:
    clock = Clock()
    ollama = provider if provider is not None else Ollama()
    service = GatewayService(
        db, ROUTES, {"ollama": ollama}, deadline_seconds=60.0, max_concurrent=4,  # type: ignore[arg-type]
        clock=clock, sleep=clock.sleep, backoff=lambda: 0.2, quality_admission=Admission(),  # type: ignore[arg-type]
    )  # fmt: skip
    return service, ollama


# ================================================================== configuration


def test_tier_defaults_to_standard_and_accepts_quality() -> None:
    routes = parse_model_routes({"models": [
        {"alias": "local", "provider": "ollama", "model": "llama3.2:3b", "max_output_tokens": 512},
        {"alias": "quality", "provider": "ollama", "model": "qwen3:14b", "max_output_tokens": 512,
         "think": False, "tier": "quality"},
    ]})  # fmt: skip
    local, quality = routes.get("local"), routes.get("quality")
    assert local is not None
    assert quality is not None
    assert (local.tier, local.quality, local.think) == (TIER_STANDARD, False, None)
    assert (quality.tier, quality.quality, quality.think) == (TIER_QUALITY, True, False)


@pytest.mark.parametrize("tier", ["premium", "Quality", "", 1, True])
def test_unknown_tiers_are_refused(tier: object) -> None:
    with pytest.raises(Exception, match="tier: must be one of"):
        parse_model_routes({"models": [{"alias": "m", "provider": "ollama", "model": "x",
                                        "max_output_tokens": 8, "tier": tier}]})  # fmt: skip


def test_a_quality_tier_does_not_make_an_external_route_local() -> None:
    routes = parse_model_routes({"models": [
        {"alias": "big", "provider": "groq", "model": "vendor/m", "max_output_tokens": 8,
         "verified_on": dt.date(2026, 11, 25), "tier": "quality"},
    ]})  # fmt: skip
    route = routes.get("big")
    assert route is not None
    assert (route.external, route.quality) == (True, True)  # both gates apply


def test_the_example_file_has_a_standard_default_and_an_opt_in_quality_route() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    # The example's two external placeholders are refused on purpose; check the local routes.
    local_part = text[text.index("# Local Ollama") :]
    from tomllib import loads

    routes = parse_model_routes(loads(local_part))
    local, quality = routes.get("local"), routes.get("quality")
    assert local is not None
    assert quality is not None
    assert (local.model, local.tier, local.think) == ("llama3.2:3b", TIER_STANDARD, None)
    assert (quality.model, quality.tier, quality.think) == ("qwen3:14b", TIER_QUALITY, False)
    with pytest.raises(Exception, match="replace the placeholder"):
        load_model_routes_file(EXAMPLE)  # unchanged: placeholders still refused


# ================================================================== gateway


async def test_a_quality_route_without_the_opt_in_is_refused_before_anything_is_sent() -> None:
    db = StubDb({})
    service, ollama = make(db)
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert ollama.calls == []
    assert db.rows == []  # no usage row: nothing was attempted


@pytest.mark.parametrize("value", ["true", 1, "yes", None, False, {"on": True}])
async def test_only_the_exact_value_true_opts_in(value: object) -> None:
    db = StubDb({QUALITY_MODELS_SETTING: value})
    service, ollama = make(db)
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert ollama.calls == []


async def test_the_external_opt_in_does_not_open_quality_models() -> None:
    service, ollama = make(StubDb({EXTERNAL_INFERENCE_SETTING: True}))
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert ollama.calls == []


@pytest.mark.parametrize("principal", [user, api_key])
async def test_with_the_opt_in_the_quality_route_reaches_qwen_with_think_false(
    principal: Any,
) -> None:
    service, ollama = make(StubDb(dict(OPTED_IN)))
    outcome = await service.chat(principal(), cmd("quality"), request_id="r1")
    (request,) = ollama.calls
    assert (request.model, request.think) == ("qwen3:14b", False)
    assert outcome.route.alias == "quality"


async def test_the_standard_route_is_unaffected_and_sends_no_think() -> None:
    db = StubDb({})  # no opt-in at all
    service, ollama = make(db)
    await service.chat(user(), cmd("local"), request_id="r1")
    (request,) = ollama.calls
    assert (request.model, request.think) == ("llama3.2:3b", None)
    assert db.settings_reads == 0  # a standard local route never needs a workspace setting


async def test_the_opt_in_is_read_on_every_request() -> None:
    db = StubDb(dict(OPTED_IN))
    service, ollama = make(db)
    await service.chat(user(), cmd("quality"), request_id="r1")
    db.settings = {}  # an admin switches it off: the very next request is refused
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await service.chat(user(), cmd("quality"), request_id="r2")
    assert len(ollama.calls) == 1


async def test_a_failing_quality_model_never_falls_back_to_the_default() -> None:
    from nexus.modules.gateway.providers.base import ProviderRejectedError

    service, ollama = make(StubDb(dict(OPTED_IN)), Ollama([ProviderRejectedError(http_status=404)]))
    with pytest.raises(errors.ProviderFailedError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    assert [c.model for c in ollama.calls] == ["qwen3:14b"]  # once, and never llama3.2:3b


async def test_the_models_list_shows_tier_and_opt_in_availability() -> None:
    db = StubDb({})
    service, _ = make(db)
    before = {i.route.alias: i.available for i in await service.list_models(user())}
    assert before == {"local": True, "quality": False}
    db.settings = dict(OPTED_IN)
    after = {i.route.alias: i.available for i in await service.list_models(user())}
    assert after == {"local": True, "quality": True}


async def test_refusals_log_the_alias_only(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    service, _ = make(StubDb({}))
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await service.chat(user(), cmd("quality"), request_id="r1")
    logged = caplog.text + capsys.readouterr().out
    assert "llm_quality_model_refused" in logged
    assert "summarize the quarterly numbers" not in logged  # never the prompt


# ================================================================== RAG routing


class Gateway:
    """The RAG service's view of the gateway: routes, the two opt-ins, chat."""

    def __init__(self, *, quality: bool = False) -> None:
        self.routes = ROUTES
        self.quality = quality
        self.chats: list[Any] = []

    async def external_inference_enabled(self, principal: Any) -> bool:
        return False

    async def quality_models_enabled(self, principal: Any) -> bool:
        return self.quality

    async def chat(self, principal: Any, command: Any, *, request_id: str) -> ChatOutcome:
        self.chats.append(command)
        result = ProviderResult("It moves to March [S1].", "stop", 10, 5)
        return ChatOutcome(uuid.uuid4(), request_id, self.routes.get(command.model), result, 3)  # type: ignore[arg-type]


class P:
    tenant_id = uuid.uuid4()


def rag(gateway: Gateway, default_model: str | None = "local") -> RagService:
    return RagService(
        Retriever([chunk("The launch moves to March.")]), gateway,  # type: ignore[arg-type]
        default_model=default_model, context_max_chars=12_000, max_output_tokens=300,
        min_score=0.0,
    )  # fmt: skip


async def ask(service: RagService, model: str | None = None) -> Any:
    query = RagQuery(question="When is the launch?", model=model)
    return await service.query(P(), query, request_id="req")  # type: ignore[arg-type]


async def test_ordinary_rag_requests_use_the_default_never_qwen() -> None:
    gateway = Gateway(quality=True)  # even with the opt-in
    result = await ask(rag(gateway))
    assert [c.model for c in gateway.chats] == ["local"]
    assert result.answer.outcome.route.model == "llama3.2:3b"


async def test_an_explicit_quality_request_without_the_opt_in_is_refused_not_downgraded() -> None:
    gateway = Gateway(quality=False)
    with pytest.raises(errors.QualityModelsNotEnabledError):
        await ask(rag(gateway), model="quality")
    assert gateway.chats == []  # neither qwen nor, silently, llama


async def test_an_explicit_quality_request_with_the_opt_in_uses_qwen() -> None:
    gateway = Gateway(quality=True)
    result = await ask(rag(gateway), model="quality")
    assert [c.model for c in gateway.chats] == ["quality"]
    assert result.answer.status == "answered"


def test_a_quality_route_can_never_be_the_default_answer_model() -> None:
    with pytest.raises(ConfigurationError, match="must be a standard route"):
        rag(Gateway(), default_model="quality")
    rag(Gateway(), default_model="local")  # standard: fine
    rag(Gateway(), default_model=None)  # retrieval-only deployments: fine
    rag(Gateway(), default_model="unknown")  # unknown aliases still fail per request (404)
