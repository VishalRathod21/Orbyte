"""``POST /v1/llm/chat`` and ``GET /v1/llm/models`` (task G1, ADR-0024).

Session or API key, permission ``gateway:use``. Thin: validation here, rules in GatewayService.
The request schema is strict: unknown fields are refused, so streaming, tools, images, ``n`` and
any client-chosen provider or model id can't be smuggled through.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nexus.core.security.principal import Principal
from nexus.modules.gateway.errors import GatewayError
from nexus.modules.gateway.providers.base import ChatMessage
from nexus.modules.gateway.service import ChatCommand, GatewayService
from nexus.modules.identity.deps import require

router = APIRouter(prefix="/v1/llm", tags=["llm"])

MAX_MESSAGES = 100
MAX_MESSAGE_CHARS = 100_000
MAX_TOTAL_CHARS = 400_000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MessageIn(_Strict):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ChatRequest(_Strict):
    # An operator-defined alias, never a provider model id.
    model: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    messages: list[MessageIn] = Field(min_length=1, max_length=MAX_MESSAGES)
    max_output_tokens: int | None = Field(default=None, ge=1, le=10_000_000)
    temperature: float | None = Field(default=None, ge=0, le=2)

    @model_validator(mode="after")
    def _check_messages(self) -> Self:
        if self.messages[-1].role != "user":
            raise ValueError("the last message must have the role 'user'")
        if any(m.role == "system" for m in self.messages[1:]):
            raise ValueError("a system message is only allowed first")
        if sum(len(m.content) for m in self.messages) > MAX_TOTAL_CHARS:
            raise ValueError(f"messages exceed {MAX_TOTAL_CHARS} characters in total")
        return self


class MessageOut(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str


class UsageOut(BaseModel):
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    source: Literal["provider_reported", "unavailable"]


class ChatResponse(BaseModel):
    id: uuid.UUID
    request_id: str
    # The route that answered. When a configured fallback answered, `fallback_from` names the
    # route that was requested and failed (Phase 2); otherwise it is null.
    model: str
    fallback_from: str | None = None
    provider: str
    provider_model: str
    output: MessageOut
    finish_reason: str
    usage: UsageOut
    latency_ms: int


class ModelOut(BaseModel):
    model: str
    provider: str
    provider_model: str
    external: bool
    max_output_tokens: int
    temperature: bool
    # G2.12: "quality" routes need the workspace setting quality_models_enabled = true.
    tier: Literal["standard", "quality"]
    available: bool
    # Phase 2: declared by the operator; null when not declared. Prices are micro-US-dollars per
    # million tokens (local models: 0).
    context_window: int | None = None
    input_price_microusd_per_mtok: int | None = None
    output_price_microusd_per_mtok: int | None = None
    fallback: str | None = None


class ProviderOut(BaseModel):
    provider: str
    external: bool
    configured: bool
    routes: list[str]
    # This API process's circuit breaker: closed, open or half_open.
    circuit: Literal["closed", "open", "half_open"]
    consecutive_failures: int
    retry_after_seconds: int
    # Local providers only (a free probe); null = not probed.
    reachable: bool | None


class ProviderList(BaseModel):
    items: list[ProviderOut]


class UsageRow(BaseModel):
    day: datetime.date
    model: str
    actor_type: Literal["user", "api_key", "task"]
    attempts: int
    succeeded: int
    failed: int
    fallback_attempts: int
    input_tokens: int
    output_tokens: int
    succeeded_without_usage: int
    # Sum over attempts that have a cost; attempts without one are counted next to it, so a
    # partial total is never shown as complete. Nano-US-dollars (10^-9 USD).
    cost_nanousd: int
    succeeded_without_cost: int


class UsageSummary(BaseModel):
    days: int
    items: list[UsageRow]


class ModelList(BaseModel):
    items: list[ModelOut]


def get_gateway(request: Request) -> GatewayService:
    service: GatewayService = request.app.state.gateway
    return service


GatewayDep = Annotated[GatewayService, Depends(get_gateway)]
GatewayUser = Annotated[Principal, Depends(require("gateway:use", allow_api_key=True))]
# Phase 2: operational views. Health: owners, admins and developers (`observability:read`; API
# keys of those roles too). Usage and cost: owners and admins only, user sessions only.
Observer = Annotated[Principal, Depends(require("observability:read", allow_api_key=True))]
BillingReader = Annotated[Principal, Depends(require("billing:read"))]
MAX_USAGE_DAYS = 92


@router.post("/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest, request: Request, principal: GatewayUser, gateway: GatewayDep
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None) or uuid.uuid4().hex
    outcome = await gateway.chat(
        principal,
        ChatCommand(
            model=body.model,
            messages=[ChatMessage(m.role, m.content) for m in body.messages],
            max_output_tokens=body.max_output_tokens,
            temperature=body.temperature,
        ),
        request_id=request_id,
    )
    result, route = outcome.result, outcome.route
    reported = result.input_tokens is not None and result.output_tokens is not None
    response = ChatResponse(
        id=outcome.id,
        request_id=outcome.request_id,
        model=route.alias,
        fallback_from=outcome.fallback_from,
        provider=route.provider,
        provider_model=route.model,
        output=MessageOut(content=result.content),
        finish_reason=result.finish_reason,
        usage=UsageOut(
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            total_tokens=(result.input_tokens or 0) + (result.output_tokens or 0)
            if reported
            else None,
            source="provider_reported" if reported else "unavailable",
        ),
        latency_ms=outcome.latency_ms,
    )
    # Model output is tenant content: never cached by intermediaries.
    return JSONResponse(response.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@router.get("/models", response_model=ModelList)
async def list_models(principal: GatewayUser, gateway: GatewayDep) -> ModelList:
    return ModelList(
        items=[
            ModelOut(
                model=info.route.alias,
                provider=info.route.provider,
                provider_model=info.route.model,
                external=info.route.external,
                max_output_tokens=info.route.max_output_tokens,
                temperature=info.route.temperature,
                tier=info.route.tier,
                available=info.available,
                context_window=info.route.context_window,
                input_price_microusd_per_mtok=info.route.input_price_microusd_per_mtok,
                output_price_microusd_per_mtok=info.route.output_price_microusd_per_mtok,
                fallback=info.route.fallback,
            )
            for info in await gateway.list_models(principal)
        ]
    )


@router.get("/providers", response_model=ProviderList)
async def provider_health(principal: Observer, gateway: GatewayDep) -> ProviderList:
    """Provider configuration and health as this API process sees it (Phase 2).

    Never a key, a URL or a model's output. Only the local Ollama server is probed.
    """
    return ProviderList(
        items=[
            ProviderOut(
                provider=h.provider,
                external=h.external,
                configured=h.configured,
                routes=list(h.routes),
                circuit=h.circuit,
                consecutive_failures=h.consecutive_failures,
                retry_after_seconds=h.retry_after_seconds,
                reachable=h.reachable,
            )
            for h in await gateway.provider_health()
        ]
    )


@router.get("/usage", response_model=UsageSummary)
async def usage_summary(
    principal: BillingReader,
    gateway: GatewayDep,
    days: Annotated[int, Query(ge=1, le=MAX_USAGE_DAYS)] = 7,
) -> UsageSummary:
    """The workspace's model usage by UTC day, model and actor type (Phase 2).

    Counts, tokens and costs only. Owners and admins (`billing:read`), user sessions only.
    """
    rows = await gateway.usage_summary(principal, days=days)
    return UsageSummary(
        days=days,
        items=[
            UsageRow(
                day=r["day"],
                model=str(r["model_alias"]),
                actor_type=r["actor_type"],
                attempts=int(str(r["attempts"])),
                succeeded=int(str(r["succeeded"])),
                failed=int(str(r["failed"])),
                fallback_attempts=int(str(r["fallback_attempts"])),
                input_tokens=int(str(r["input_tokens"])),
                output_tokens=int(str(r["output_tokens"])),
                succeeded_without_usage=int(str(r["succeeded_without_usage"])),
                cost_nanousd=int(str(r["cost_nanousd"])),
                succeeded_without_cost=int(str(r["succeeded_without_cost"])),
            )
            for r in rows
        ],
    )


async def _gateway_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, GatewayError) else GatewayError()
    headers = {"Retry-After": str(err.retry_after)} if err.retry_after is not None else {}
    body = {
        "type": "about:blank",
        "title": err.title,
        "status": err.status,
        "detail": err.detail,
        "code": err.code,
    }
    return JSONResponse(
        body, status_code=err.status, headers=headers, media_type="application/problem+json"
    )


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(GatewayError, _gateway_error)
