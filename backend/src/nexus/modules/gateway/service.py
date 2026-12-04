"""The non-streaming gateway: alias -> privacy check -> one provider -> usage row (ADR-0024).

Order of checks for ``chat`` (each one ends the request before the next runs):

1. the alias exists in the operator's routes file (404);
2. the request shape fits the route (422);
3. **privacy**: an external route needs the workspace opt-in, read from the database on every
   request. Without it the request ends here: no provider object is touched, so no network call
   can happen (403);
4. the route's provider is configured (503);
5. a concurrency slot is free (503, no queueing).

Then at most two attempts inside one total deadline. A second attempt happens only after a
"not sent" failure (no connection was established). Timeouts, 429, 5xx and broken connections are
never retried: the provider may already be processing the request. There is no fallback to another
provider. Every attempt, successful or not, is recorded as a usage event.

When the usage write itself fails:

* after a provider **failure**, the write failure is logged and the provider's error still decides
  the outcome (a 429 stays a 429 with its Retry-After; a "not sent" failure still gets its retry);
* after a provider **success**, the request fails with a fixed 500 and the answer is withheld: a
  successful inference is never reported without its usage record.
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import Final

import httpx
from redis.asyncio import Redis

from nexus.core.config import ConfigurationError, Settings
from nexus.core.logging import get_logger
from nexus.core.metrics import (
    LLM_ATTEMPTS,
    LLM_COST,
    LLM_FALLBACKS,
    LLM_LATENCY,
    LLM_TOKENS,
    REGISTRY,
)
from nexus.core.security.principal import Principal
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext, TenantDatabase
from nexus.modules.gateway import usage
from nexus.modules.gateway.breaker import CircuitBreakers
from nexus.modules.gateway.errors import (
    ExternalInferenceNotEnabledError,
    GatewayError,
    GatewaySaturatedError,
    ModelNotFoundError,
    ProviderCircuitOpenError,
    ProviderFailedError,
    ProviderNotConfiguredError,
    ProviderRateLimitedResponseError,
    ProviderTimeoutResponseError,
    ProviderUnreachableError,
    QualityConcurrencyLimitedError,
    QualityLimiterUnavailableError,
    QualityModelsNotEnabledError,
    QualityQuotaExceededError,
    SystemInferenceRefusedError,
    TemperatureNotSupportedError,
    UsageRecordingFailedError,
    WorkspaceQuotaExceededError,
    WorkspaceQuotaUnavailableError,
)
from nexus.modules.gateway.model_routes import (
    EXTERNAL_PROVIDERS,
    LOCAL_PROVIDERS,
    ModelRoute,
    ModelRoutes,
    load_model_routes_file,
)
from nexus.modules.gateway.providers.base import (
    ChatMessage,
    ChatProvider,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRequest,
    ProviderResult,
    ProviderTimeoutError,
)
from nexus.modules.gateway.providers.fake import FAKE_PROVIDER, FakeProvider
from nexus.modules.gateway.providers.ollama import OLLAMA_PROVIDER, OllamaProvider
from nexus.modules.gateway.providers.openai_compatible import (
    OpenAICompatibleProvider,
    new_http_client,
)
from nexus.modules.gateway.quality_limits import (
    CONCURRENCY_RETRY_AFTER,
    LEASE_MARGIN_SECONDS,
    UNAVAILABLE_RETRY_AFTER,
    Permit,
    QualityAdmission,
    QualityConcurrencyLimited,
    QualityLimiterUnavailable,
    QualityLimits,
    QualityQuotaExceeded,
)
from nexus.modules.gateway.quota import (
    WorkspaceQuota,
    WorkspaceQuotaExceeded,
    WorkspaceQuotaUnavailable,
)

log = get_logger(__name__)

# The key in ``tenants.settings``. Only the exact JSON value ``true`` enables external inference;
# a missing key, ``"true"``, ``1`` or anything else keeps the workspace local-only.
EXTERNAL_INFERENCE_SETTING: Final = "external_inference_enabled"
# G2.12 (ADR-0034): the same rule for ``tier = "quality"`` routes (larger, slower local models).
QUALITY_MODELS_SETTING: Final = "quality_models_enabled"
MAX_ATTEMPTS: Final = 2
MAX_LATENCY_MS: Final = 600_000


@dataclass(frozen=True, slots=True)
class ChatCommand:
    model: str
    messages: Sequence[ChatMessage]
    max_output_tokens: int | None = None
    temperature: float | None = None


@dataclass(frozen=True, slots=True)
class UsageActor:
    """Who a model call is attributed to in the usage ledger, and the context it is written in."""

    tenant_id: uuid.UUID
    context: TenantContext
    actor_type: str  # "user" | "api_key" | "task"
    user_id: uuid.UUID | None = None
    api_key_id: uuid.UUID | None = None
    purpose: str | None = None  # task actors only (migration 0020)
    fallback_from: str | None = None  # Phase 2: the route that failed before this one (0021)

    @classmethod
    def of(cls, principal: Principal) -> UsageActor:
        is_key = principal.api_key_id is not None
        return cls(
            tenant_id=principal.tenant_id,
            context=principal.tenant_context(),
            actor_type="api_key" if is_key else "user",
            user_id=None if is_key else principal.user_id,
            api_key_id=principal.api_key_id,
        )


# Purposes a task may make model calls under (ADR-0040, ADR-0044). Adding one is a security
# review.
SYSTEM_CHAT_PURPOSES: Final = frozenset(
    {
        SystemPurpose.TASK_SECURITY_SCREENING,
        SystemPurpose.TASK_AGENT_RUN,
        SystemPurpose.TASK_EVALUATION,
    }
)


@dataclass(frozen=True, slots=True)
class ChatOutcome:
    id: uuid.UUID
    request_id: str
    route: ModelRoute  # the route that answered (a fallback route if one was used)
    result: ProviderResult
    latency_ms: int
    fallback_from: str | None = None  # Phase 2: the requested route, when a fallback answered


@dataclass(frozen=True, slots=True)
class ModelInfo:
    route: ModelRoute
    available: bool


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    provider: str
    external: bool
    configured: bool  # an adapter exists (a key for external providers, a URL for Ollama)
    routes: tuple[str, ...]
    circuit: str  # closed | open | half_open (this process)
    consecutive_failures: int
    retry_after_seconds: int
    reachable: bool | None  # local probe result; None = not probed (external or unconfigured)


def _backoff() -> float:
    return 0.1 + random.random() * 0.2  # noqa: S311 - retry jitter, not a secret


# G2.13: the gateway's own backstop beyond a provider's deadline handling. Providers enforce
# ``time_left`` themselves (Ollama: asyncio.timeout around the HTTP call); if one ever doesn't,
# the call is cancelled here shortly after, so timed-out work can't continue indefinitely.
DEADLINE_GRACE_SECONDS: Final = 1.0


async def _bounded(
    provider: ChatProvider, request: ProviderRequest, time_left: float
) -> ProviderResult:
    try:
        async with asyncio.timeout(time_left + DEADLINE_GRACE_SECONDS):
            return await provider.complete(request, time_left=time_left)
    except TimeoutError:
        # Cancelled by the backstop: an ambiguous timeout, never retried (it may have been sent).
        raise ProviderTimeoutError() from None


def _client_error(exc: ProviderError) -> GatewayError:
    cause = exc.error_class
    if not exc.sent:
        return ProviderUnreachableError(cause=cause)
    if isinstance(exc, ProviderTimeoutError):
        return ProviderTimeoutResponseError(cause=cause)
    if isinstance(exc, ProviderRateLimitedError):
        return ProviderRateLimitedResponseError(retry_after=exc.retry_after, cause=cause)
    return ProviderFailedError(cause=cause)


# Phase 2 (ADR-0041): failures after which a configured fallback route is tried. The provider is
# unreachable, known to be failing, or answered with a server error; nothing usable came back. Not
# a timeout (the deadline is spent and the request may have been processed), not a rejected
# request, a rate limit or an authentication failure (those would fail the same way or hide a
# configuration problem).
FALLBACK_CAUSES: Final = frozenset(
    {"not_sent", "transport_error", "provider_unavailable", "invalid_status", "circuit_open"}
)


class GatewayService:
    def __init__(
        self,
        db: TenantDatabase,
        routes: ModelRoutes,
        providers: Mapping[str, ChatProvider],
        *,
        deadline_seconds: float,
        max_concurrent: int,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff: Callable[[], float] = _backoff,
        quality_admission: QualityAdmission | None = None,
        breakers: CircuitBreakers | None = None,
        workspace_quota: WorkspaceQuota | None = None,
    ) -> None:
        self.db = db
        # Phase 2 (ADR-0041): optional daily request quota per workspace, all routes.
        self.workspace_quota = workspace_quota
        # Phase 2 (ADR-0041): per-provider circuit breakers, per process.
        self.breakers = breakers or CircuitBreakers(clock=clock)
        # Phase 4: 1 while a provider's breaker is open (or probing), 0 when closed.
        REGISTRY.gauge(
            "nexus_llm_circuit_open",
            "1 while a provider's circuit breaker refuses requests (open or half-open probe).",
            ("provider",),
            collect=lambda: {
                (name,): 0.0 if state["state"] == "closed" else 1.0
                for name, state in self.breakers.snapshot().items()
            },
        )
        # G2.13: per-workspace limits for quality routes (None: quality routes fail closed, 503).
        self.quality_admission = quality_admission
        self.routes = routes
        self.providers = dict(providers)
        self.deadline_seconds = deadline_seconds
        self._slots = asyncio.Semaphore(max_concurrent)
        self._http_client = http_client
        self._clock = clock
        self._sleep = sleep
        self._backoff = backoff

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()

    # ------------------------------------------------------------------ privacy

    async def _workspace_settings(self, principal: Principal) -> dict[str, object]:
        async with self.db.scoped(principal.tenant_context()) as session:
            return dict(await usage.tenant_settings(session))

    async def external_inference_enabled(self, principal: Principal) -> bool:
        return (await self._workspace_settings(principal)).get(EXTERNAL_INFERENCE_SETTING) is True

    async def quality_models_enabled(self, principal: Principal) -> bool:
        """Only the exact JSON value ``true`` opts the workspace in (as for external inference)."""
        return (await self._workspace_settings(principal)).get(QUALITY_MODELS_SETTING) is True

    # ------------------------------------------------------------------ models

    async def list_models(self, principal: Principal) -> list[ModelInfo]:
        settings = (
            await self._workspace_settings(principal)
            if any(r.external or r.quality for r in self.routes.routes)
            else {}
        )
        external_ok = settings.get(EXTERNAL_INFERENCE_SETTING) is True
        quality_ok = settings.get(QUALITY_MODELS_SETTING) is True
        return [
            ModelInfo(
                route=route,
                available=route.provider in self.providers
                and (external_ok or not route.external)
                and (quality_ok or not route.quality),
            )
            for route in self.routes.routes
        ]

    # ------------------------------------------------------------------ health and usage (Phase 2)

    async def provider_health(self) -> list[ProviderHealth]:
        """Each provider a route uses: configured, breaker state, and a probe where it is free.

        Only the local Ollama server is probed (its model list). External providers are never
        called for a health check: that would spend the operator's quota and say little.
        """
        breakers = self.breakers.snapshot()
        found: list[ProviderHealth] = []
        for name in sorted(self.routes.providers()):
            provider = self.providers.get(name)
            reachable: bool | None = None
            probe = getattr(provider, "probe", None)
            if provider is not None and probe is not None:
                reachable = bool(await probe())
            state = breakers.get(name, {"state": "closed", "consecutive_failures": 0,
                                        "retry_after_seconds": 0})  # fmt: skip
            found.append(
                ProviderHealth(
                    provider=name,
                    external=name not in LOCAL_PROVIDERS,
                    configured=provider is not None,
                    routes=tuple(r.alias for r in self.routes.routes if r.provider == name),
                    circuit=str(state["state"]),
                    consecutive_failures=int(str(state["consecutive_failures"])),
                    retry_after_seconds=int(str(state["retry_after_seconds"])),
                    reachable=reachable,
                )
            )
        return found

    async def usage_summary(self, principal: Principal, *, days: int) -> list[dict[str, object]]:
        async with self.db.scoped(principal.tenant_context()) as session:
            return await usage.summary(session, days=days)

    # ------------------------------------------------------------------ chat

    async def chat(
        self, principal: Principal, command: ChatCommand, *, request_id: str
    ) -> ChatOutcome:
        route = self.routes.get(command.model)
        if route is None:
            raise ModelNotFoundError()
        if command.temperature is not None and not route.temperature:
            raise TemperatureNotSupportedError()
        if route.external and not await self.external_inference_enabled(principal):
            log.warning(
                "llm_external_inference_refused", model_alias=route.alias, provider=route.provider
            )
            raise ExternalInferenceNotEnabledError()
        if route.quality and not await self.quality_models_enabled(principal):
            log.warning("llm_quality_model_refused", model_alias=route.alias)
            raise QualityModelsNotEnabledError()
        provider = self.providers.get(route.provider)
        if provider is None:
            raise ProviderNotConfiguredError()
        if self._slots.locked():
            raise GatewaySaturatedError(retry_after=1)
        await self._take_workspace_quota(principal)
        actor = UsageActor.of(principal)
        if not route.quality:
            async with self._slots:
                return await self._run_or_fall_back(actor, route, provider, command, request_id)
        permit = await self._admit_quality(principal, route)
        try:
            async with self._slots:
                return await self._run_or_fall_back(actor, route, provider, command, request_id)
        finally:
            # Success, provider error, timeout or cancellation: the permit always goes back.
            # Shielded so a second cancellation can't skip it (the lease would expire anyway).
            assert self.quality_admission is not None  # noqa: S101 - admitted above
            await asyncio.shield(self.quality_admission.release(permit))

    async def system_chat(
        self, context: TenantContext, command: ChatCommand, *, request_id: str
    ) -> ChatOutcome:
        """A model call made by a tenant task instead of a user or API key (ADR-0040).

        Much narrower than :meth:`chat`, and fail-closed:

        * the context must be a **task** context with a purpose in ``SYSTEM_CHAT_PURPOSES``;
        * the route must be **local** (``external`` is refused whatever the workspace's own
          opt-in says: a task never sends workspace content to a third party) and
          **standard tier** (a task never spends a workspace's quality quota);
        * the same global concurrency limit, per-route deadline, single not-sent retry and
          required usage record apply. The usage row is attributed to the task and its purpose.

        Refusals raise :class:`SystemInferenceRefusedError` before anything is sent.
        """
        route = self.routes.get(command.model)
        if route is None:
            raise ModelNotFoundError()
        if (
            context.actor_type is not ActorType.TASK
            or context.purpose not in SYSTEM_CHAT_PURPOSES
            or context.user_id is not None
        ):
            log.error("llm_system_inference_refused", reason="context")
            raise SystemInferenceRefusedError()
        if route.external or route.quality:
            log.error(
                "llm_system_inference_refused",
                reason="external" if route.external else "quality",
                model_alias=route.alias,
            )
            raise SystemInferenceRefusedError()
        if command.temperature is not None and not route.temperature:
            raise TemperatureNotSupportedError()
        provider = self.providers.get(route.provider)
        if provider is None:
            raise ProviderNotConfiguredError()
        if self._slots.locked():
            raise GatewaySaturatedError(retry_after=1)
        actor = UsageActor(
            tenant_id=context.tenant_id,
            context=context,
            actor_type="task",
            purpose=context.purpose.value,
        )
        async with self._slots:
            return await self._run_or_fall_back(actor, route, provider, command, request_id)

    async def _run_or_fall_back(
        self,
        actor: UsageActor,
        route: ModelRoute,
        provider: ChatProvider,
        command: ChatCommand,
        request_id: str,
    ) -> ChatOutcome:
        """Run on ``route``; on a provider-side failure, once on its configured fallback.

        The fallback route was checked at load time (local never to external, standard never to
        quality), so every workspace opt-in that admitted ``route`` also covers it. It is tried
        once, never chained further, inside the same concurrency slot and quality permit. Both
        routes' attempts are recorded; the fallback's rows name the route that failed.
        """
        try:
            return await self._run(actor, route, provider, command, request_id)
        except GatewayError as exc:
            target = self.routes.get(route.fallback) if route.fallback else None
            target_provider = self.providers.get(target.provider) if target else None
            if target is None or target_provider is None or exc.cause not in FALLBACK_CAUSES:
                raise
            log.warning(
                "llm_fallback",
                model_alias=route.alias,
                fallback_alias=target.alias,
                cause=exc.cause,
            )
            fallback = replace(
                command,
                model=target.alias,
                temperature=command.temperature if target.temperature else None,
            )
            outcome = await self._run(
                replace(actor, fallback_from=route.alias),
                target,
                target_provider,
                fallback,
                request_id,
            )
            return replace(outcome, fallback_from=route.alias)

    async def _take_workspace_quota(self, principal: Principal) -> None:
        quota = self.workspace_quota
        if quota is None or not quota.enabled:
            return
        try:
            await quota.take(principal.tenant_id)
        except WorkspaceQuotaExceeded as exc:
            raise WorkspaceQuotaExceededError(retry_after=exc.retry_after) from None
        except WorkspaceQuotaUnavailable:
            raise WorkspaceQuotaUnavailableError(retry_after=UNAVAILABLE_RETRY_AFTER) from None

    # ------------------------------------------------------------------ streaming (Phase 3)

    async def chat_stream(
        self, principal: Principal, command: ChatCommand, *, request_id: str
    ) -> AsyncGenerator[str | ChatOutcome, None]:
        """Like :meth:`chat`, but yields the answer's text as it is generated (ADR-0042).

        Yields text deltas (``str``) and, last, the :class:`ChatOutcome` (usage recorded). The same
        checks run first, in the same order, and the concurrency slot and quality permit are held
        until the stream ends. A provider without streaming (the external adapters) yields its
        whole answer as one delta. A configured fallback is used only **before the first delta**:
        once text has reached the caller, a failure ends the stream with an error instead of
        switching models mid-answer. If the caller stops reading (a disconnected client), the
        provider call is closed, which makes Ollama stop generating, and the attempt is recorded
        as ``failed`` with ``error_class = cancelled``.
        """
        route = self.routes.get(command.model)
        if route is None:
            raise ModelNotFoundError()
        if command.temperature is not None and not route.temperature:
            raise TemperatureNotSupportedError()
        if route.external and not await self.external_inference_enabled(principal):
            raise ExternalInferenceNotEnabledError()
        if route.quality and not await self.quality_models_enabled(principal):
            raise QualityModelsNotEnabledError()
        provider = self.providers.get(route.provider)
        if provider is None:
            raise ProviderNotConfiguredError()
        if self._slots.locked():
            raise GatewaySaturatedError(retry_after=1)
        await self._take_workspace_quota(principal)
        actor = UsageActor.of(principal)
        permit = await self._admit_quality(principal, route) if route.quality else None
        try:
            async with (
                self._slots,
                aclosing(
                    self._stream_or_fall_back(actor, route, provider, command, request_id)
                ) as items,
            ):
                async for item in items:
                    yield item
        finally:
            if permit is not None:
                assert self.quality_admission is not None  # noqa: S101 - admitted above
                await asyncio.shield(self.quality_admission.release(permit))

    async def _stream_or_fall_back(
        self,
        actor: UsageActor,
        route: ModelRoute,
        provider: ChatProvider,
        command: ChatCommand,
        request_id: str,
    ) -> AsyncGenerator[str | ChatOutcome, None]:
        started = False
        try:
            async with aclosing(
                self._stream_route(actor, route, provider, command, request_id)
            ) as items:
                async for item in items:
                    started = started or isinstance(item, str)
                    yield item
            return
        except GatewayError as exc:
            target = self.routes.get(route.fallback) if route.fallback else None
            target_provider = self.providers.get(target.provider) if target else None
            if (
                started
                or target is None
                or target_provider is None
                or exc.cause not in FALLBACK_CAUSES
            ):
                raise
            log.warning(
                "llm_fallback", model_alias=route.alias, fallback_alias=target.alias,
                cause=exc.cause,
            )  # fmt: skip
            fallback = replace(
                command,
                model=target.alias,
                temperature=command.temperature if target.temperature else None,
            )
        async with aclosing(
            self._stream_route(
                replace(actor, fallback_from=route.alias), target, target_provider, fallback,
                request_id,
            )
        ) as items:  # fmt: skip
            async for item in items:
                yield (
                    replace(item, fallback_from=route.alias)
                    if isinstance(item, ChatOutcome)
                    else item
                )

    async def _stream_route(
        self,
        actor: UsageActor,
        route: ModelRoute,
        provider: ChatProvider,
        command: ChatCommand,
        request_id: str,
    ) -> AsyncGenerator[str | ChatOutcome, None]:
        stream = getattr(provider, "stream", None)
        if stream is None:
            outcome = await self._run(actor, route, provider, command, request_id)
            yield outcome.result.content
            yield outcome
            return
        max_output = min(
            command.max_output_tokens or route.max_output_tokens, route.max_output_tokens
        )
        request = ProviderRequest(
            model=route.model,
            messages=tuple(command.messages),
            max_output_tokens=max_output,
            output_cap_param=route.output_cap_param,
            temperature=command.temperature,
            think=route.think,
        )
        if not self.breakers.allow(route.provider):
            await self._record_failure(
                actor, route, request_id, 1, max_output, self._clock(),
                status="not_sent", error_class="circuit_open",
            )  # fmt: skip
            raise ProviderCircuitOpenError(
                retry_after=self.breakers.retry_after(route.provider) or 1, cause="circuit_open"
            )
        deadline = self._clock() + self.deadline_for(route)
        for attempt_no in range(1, MAX_ATTEMPTS + 1):
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise ProviderTimeoutResponseError(cause="provider_timeout")
            started = self._clock()
            emitted = False
            settled = False
            try:
                # aclosing: when the caller stops reading, the provider stream is closed now,
                # not at garbage collection (Ollama stops generating when its connection closes).
                async with aclosing(stream(request, time_left=remaining)) as items:
                    async for item in items:
                        if isinstance(item, ProviderResult):
                            settled = True
                            self.breakers.record_success(route.provider)
                            try:
                                event_id, latency_ms = await self._record(
                                    actor, route, request_id, attempt_no, max_output, started,
                                    status="succeeded", result=item,
                                )  # fmt: skip
                            except Exception as exc:
                                log.error(
                                    "llm_usage_record_failed", model_alias=route.alias,
                                    provider=route.provider, status="succeeded",
                                    exc_type=type(exc).__name__,
                                )  # fmt: skip
                                raise UsageRecordingFailedError() from None
                            yield ChatOutcome(event_id, request_id, route, item, latency_ms)
                            return
                        emitted = True
                        yield item
                settled = True
                raise ProviderUnreachableError(cause="provider_unavailable")  # no final result
            except ProviderError as exc:
                settled = True
                self.breakers.record_failure(route.provider, exc.error_class)
                await self._record_failure(
                    actor, route, request_id, attempt_no, max_output, started,
                    status="failed" if exc.sent or emitted else "not_sent",
                    error_class=exc.error_class, http_status=exc.http_status,
                )  # fmt: skip
                if not exc.sent and not emitted and attempt_no < MAX_ATTEMPTS:
                    delay = self._backoff()
                    if deadline - self._clock() > delay:
                        await self._sleep(delay)
                        continue
                raise _client_error(exc) from None
            finally:
                if not settled:
                    # The caller stopped reading (disconnect) or something unexpected happened:
                    # the provider stream is closed by leaving the loop; record it once.
                    self.breakers.release_probe(route.provider)
                    await asyncio.shield(
                        self._record_failure(
                            actor, route, request_id, attempt_no, max_output, started,
                            status="failed", error_class="cancelled",
                        )
                    )  # fmt: skip
        raise ProviderUnreachableError()  # unreachable

    def deadline_for(self, route: ModelRoute) -> float:
        """The route's own deadline (G2.13), or the gateway's global one."""
        return route.timeout_seconds if route.timeout_seconds is not None else self.deadline_seconds

    async def _admit_quality(self, principal: Principal, route: ModelRoute) -> Permit:
        admission = self.quality_admission
        if admission is None:
            raise QualityLimiterUnavailableError(retry_after=UNAVAILABLE_RETRY_AFTER)
        lease = self.deadline_for(route) + LEASE_MARGIN_SECONDS
        try:
            return await admission.acquire(principal.tenant_id, lease_seconds=lease)
        except QualityConcurrencyLimited:
            log.info("llm_quality_concurrency_limited", model_alias=route.alias)
            raise QualityConcurrencyLimitedError(retry_after=CONCURRENCY_RETRY_AFTER) from None
        except QualityQuotaExceeded as exc:
            log.info("llm_quality_quota_exceeded", model_alias=route.alias)
            raise QualityQuotaExceededError(retry_after=exc.retry_after) from None
        except QualityLimiterUnavailable:
            raise QualityLimiterUnavailableError(retry_after=UNAVAILABLE_RETRY_AFTER) from None

    async def _run(
        self,
        actor: UsageActor,
        route: ModelRoute,
        provider: ChatProvider,
        command: ChatCommand,
        request_id: str,
    ) -> ChatOutcome:
        max_output = min(
            command.max_output_tokens or route.max_output_tokens, route.max_output_tokens
        )
        request = ProviderRequest(
            model=route.model,
            messages=tuple(command.messages),
            max_output_tokens=max_output,
            output_cap_param=route.output_cap_param,
            temperature=command.temperature,
            think=route.think,
        )
        deadline = self._clock() + self.deadline_for(route)
        if not self.breakers.allow(route.provider):
            retry_after = self.breakers.retry_after(route.provider) or 1
            await self._record_failure(
                actor, route, request_id, 1, max_output, self._clock(),
                status="not_sent", error_class="circuit_open",
            )  # fmt: skip
            log.warning("llm_circuit_open", model_alias=route.alias, provider=route.provider)
            raise ProviderCircuitOpenError(retry_after=retry_after, cause="circuit_open")
        settled = False
        try:
            outcome = await self._attempts(
                actor, route, provider, request, request_id, deadline=deadline
            )
            settled = True
            return outcome
        finally:
            if not settled:
                # Cancelled, or failed outside the provider call: a half-open probe is released.
                self.breakers.release_probe(route.provider)

    async def _attempts(
        self,
        actor: UsageActor,
        route: ModelRoute,
        provider: ChatProvider,
        request: ProviderRequest,
        request_id: str,
        *,
        deadline: float,
    ) -> ChatOutcome:
        max_output = request.max_output_tokens
        for attempt_no in range(1, MAX_ATTEMPTS + 1):
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise ProviderTimeoutResponseError(cause="provider_timeout")
            started = self._clock()
            try:
                result = await _bounded(provider, request, remaining)
            except ProviderError as exc:
                self.breakers.record_failure(route.provider, exc.error_class)
                # Best effort: a failed write must not replace the provider's own error.
                await self._record_failure(
                    actor, route, request_id, attempt_no, max_output, started,
                    status="failed" if exc.sent else "not_sent", error_class=exc.error_class,
                    http_status=exc.http_status, provider_request_id=exc.provider_request_id,
                )  # fmt: skip
                if not exc.sent and attempt_no < MAX_ATTEMPTS:
                    delay = self._backoff()
                    if deadline - self._clock() > delay:
                        await self._sleep(delay)
                        continue
                raise _client_error(exc) from None
            except Exception:
                # A bug or an unforeseen failure: the provider may still have been called.
                await self._record_failure(
                    actor, route, request_id, attempt_no, max_output, started,
                    status="failed", error_class="internal_error",
                )  # fmt: skip
                raise
            try:
                event_id, latency_ms = await self._record(
                    actor, route, request_id, attempt_no, max_output, started,
                    status="succeeded", result=result,
                )  # fmt: skip
            except Exception as exc:
                # Required write: no usage record, no answer. Only the exception type is logged
                # (a driver message can carry statement parameters).
                log.error(
                    "llm_usage_record_failed",
                    model_alias=route.alias,
                    provider=route.provider,
                    attempt_no=attempt_no,
                    status="succeeded",
                    exc_type=type(exc).__name__,
                )
                raise UsageRecordingFailedError() from None
            finally:
                self.breakers.record_success(route.provider)  # the provider answered
            return ChatOutcome(event_id, request_id, route, result, latency_ms)
        raise ProviderUnreachableError()  # unreachable: the loop always returns or raises

    async def _record_failure(  # noqa: PLR0917 - one flat row
        self,
        actor: UsageActor,
        route: ModelRoute,
        request_id: str,
        attempt_no: int,
        max_output: int,
        started: float,
        *,
        status: str,
        error_class: str,
        http_status: int | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        """Record a failed attempt. A write failure is logged and swallowed, so the caller's own
        error (and the retry decision) is unaffected. Cancellation is not swallowed."""
        try:
            await self._record(
                actor, route, request_id, attempt_no, max_output, started,
                status=status, error_class=error_class, http_status=http_status,
                provider_request_id=provider_request_id,
            )  # fmt: skip
        except Exception as exc:
            log.error(
                "llm_usage_record_failed",
                model_alias=route.alias,
                provider=route.provider,
                attempt_no=attempt_no,
                status=status,
                error_class=error_class,
                exc_type=type(exc).__name__,
            )

    async def _record(  # noqa: PLR0917 - one flat row
        self,
        actor: UsageActor,
        route: ModelRoute,
        request_id: str,
        attempt_no: int,
        max_output: int,
        started: float,
        *,
        status: str,
        error_class: str | None = None,
        http_status: int | None = None,
        provider_request_id: str | None = None,
        result: ProviderResult | None = None,
    ) -> tuple[uuid.UUID, int]:
        latency_ms = max(0, min(MAX_LATENCY_MS, round((self._clock() - started) * 1000)))
        recorded_status = result.http_status if result else http_status
        if recorded_status is not None and not 100 <= recorded_status <= 599:
            recorded_status = None  # the column only holds real HTTP statuses (migration 0012)
        event = usage.UsageEvent(
            tenant_id=actor.tenant_id,
            request_id=request_id,
            attempt_no=attempt_no,
            actor_type=actor.actor_type,
            user_id=actor.user_id,
            api_key_id=actor.api_key_id,
            purpose=actor.purpose,
            model_alias=route.alias,
            provider=route.provider,
            provider_model=route.model,
            external=route.external,
            status=status,
            cost_nanousd=route.cost_nanousd(result.input_tokens, result.output_tokens)
            if result
            else None,
            fallback_from=actor.fallback_from,
            error_class=error_class,
            http_status=recorded_status,
            input_tokens=result.input_tokens if result else None,
            output_tokens=result.output_tokens if result else None,
            finish_reason=result.finish_reason if result else None,
            max_output_tokens=max_output,
            latency_ms=latency_ms,
            provider_request_id=result.provider_request_id if result else provider_request_id,
        )
        async with self.db.scoped(actor.context) as session:
            event_id = await usage.record(session, event)
        # Phase 4 (ADR-0043): process metrics. Aliases and classes only: no tenant, no content.
        LLM_ATTEMPTS.inc(
            provider=route.provider, model=route.alias, actor=actor.actor_type, status=status,
            error=error_class or "",
        )  # fmt: skip
        LLM_LATENCY.observe(latency_ms / 1000, provider=route.provider, model=route.alias)
        if event.input_tokens is not None and event.output_tokens is not None:
            LLM_TOKENS.inc(event.input_tokens, model=route.alias, direction="input")
            LLM_TOKENS.inc(event.output_tokens, model=route.alias, direction="output")
        if event.cost_nanousd:
            LLM_COST.inc(event.cost_nanousd, model=route.alias)
        if actor.fallback_from is not None and status == "succeeded":
            LLM_FALLBACKS.inc(from_model=actor.fallback_from, to_model=route.alias)
        log.info(
            "llm_attempt",
            model_alias=route.alias,
            provider=route.provider,
            external=route.external,
            actor_type=actor.actor_type,
            attempt_no=attempt_no,
            status=status,
            error_class=error_class,
            http_status=event.http_status,
            latency_ms=latency_ms,
            # Not "…_tokens": the log redactor masks any field whose name contains "token".
            usage_in=event.input_tokens,
            usage_out=event.output_tokens,
        )
        return event_id, latency_ms


# ---------------------------------------------------------------------------- wiring


def load_routes(settings: Settings) -> ModelRoutes:
    """Read the operator's routes file at startup. No file means no models (every alias is 404)."""
    if settings.llm_models_file is None:
        return ModelRoutes()
    routes = load_model_routes_file(settings.llm_models_file)
    if settings.is_deployed and FAKE_PROVIDER in routes.providers():
        raise ConfigurationError(
            "NEXUS_LLM_MODELS_FILE uses the fake provider, which is refused in staging/production"
        )
    return routes


def build_gateway_service(
    settings: Settings, db: TenantDatabase, redis: Redis | None = None
) -> GatewayService:
    routes = load_routes(settings)
    client = new_http_client(connect_timeout=settings.llm_connect_timeout_seconds)
    providers: dict[str, ChatProvider] = {}
    if FAKE_PROVIDER in routes.providers():
        providers[FAKE_PROVIDER] = FakeProvider()
    # Local Ollama: only with an explicit URL (validated to local hosts). Without it, ollama routes
    # answer 503 provider_not_configured; nothing falls back to another provider.
    if OLLAMA_PROVIDER in routes.providers() and settings.llm_ollama_url is not None:
        providers[OLLAMA_PROVIDER] = OllamaProvider(
            settings.llm_ollama_url,
            client=client,
            num_ctx=settings.llm_ollama_num_ctx,
            num_thread=settings.llm_ollama_num_thread,
        )
    configured = {"groq": settings.llm_groq_api_key, "gemini": settings.llm_gemini_api_key}
    for name in sorted(EXTERNAL_PROVIDERS):
        api_key = configured[name]
        if api_key is not None:  # no key: the provider stays absent (503), never a blank key
            providers[name] = OpenAICompatibleProvider(name, api_key=api_key, client=client)
    return GatewayService(
        db,
        routes,
        providers,
        deadline_seconds=settings.llm_request_timeout_seconds,
        max_concurrent=settings.llm_max_concurrent_requests,
        http_client=client,
        quality_admission=(
            QualityAdmission(
                redis,
                QualityLimits(
                    max_concurrent=settings.llm_quality_max_concurrent_per_workspace,
                    requests_per_day=settings.llm_quality_requests_per_day_per_workspace,
                ),
            )
            if redis is not None
            else None
        ),
        breakers=CircuitBreakers(
            threshold=settings.llm_circuit_failure_threshold,
            cooldown=settings.llm_circuit_cooldown_seconds,
        ),
        # Without Redis an enabled quota cannot be enforced: the quota object then fails closed.
        workspace_quota=WorkspaceQuota(
            redis, requests_per_day=settings.llm_requests_per_day_per_workspace
        ),
    )
