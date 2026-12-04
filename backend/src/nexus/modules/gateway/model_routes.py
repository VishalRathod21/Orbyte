"""Model routes file: operator-defined aliases for the non-streaming gateway (ADR-0024).

Clients name an **alias** (for example ``fast``); the operator's file maps it to one provider and
that provider's own model id. No model id exists anywhere in the code. TOML, standard library
only, local disk only, validated as strictly as the catalog files: unknown keys, wrong types and
duplicates are all refused, and every problem is reported at once.

    [[models]]
    alias = "fast"
    provider = "groq"                 # groq | gemini | ollama | fake
    model = "<the provider's model id>"
    max_output_tokens = 1024
    verified_on = 2026-11-25          # the day you checked the id and limits in your account
    output_cap_param = "max_completion_tokens"   # optional; or "max_tokens"
    temperature = false               # optional; true lets clients send a temperature
    think = false                     # optional, ollama only (G2.11): Ollama's reasoning switch
    tier = "standard"                 # optional (G2.12): "standard" (default) or "quality"
    timeout_seconds = 120             # optional (G2.13): this route's total deadline, 1-600 s
                                      # (default: NEXUS_LLM_REQUEST_TIMEOUT_SECONDS, 60 s)
    evidence_chaining = false         # optional (G3.5 follow-up): true for a model that reliably
                                      # follows multi-source instructions; document answers then
                                      # use the "chained" prompt profile (docs/rag.md)
    context_window = 8192             # optional (Phase 2): the model's context, in tokens
    input_price_microusd_per_mtok = 50000    # optional (Phase 2): price per million input tokens,
    output_price_microusd_per_mtok = 80000   # in micro-US-dollars (50000 = $0.05); local
                                      # providers default to 0, external ones to "unknown"
    fallback = "other-alias"          # optional (Phase 2): tried once when this route's provider
                                      # is unreachable or failing (docs/llm-gateway.md)

Fallback is explicit, one level, and never crosses a boundary: a local route may only fall back
to a local route, and a standard route only to a standard route. The response and the usage
ledger both name the route that answered and the one that failed.

A ``quality`` route is opt-in per workspace (``quality_models_enabled``, ADR-0034) and can never be
the default answer model; callers reach it only by naming its alias.

One alias maps to exactly one provider. Without ``fallback`` nothing is ever tried instead.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from nexus.modules.gateway.catalog import (
    ALIAS_RE,
    MAX_MODEL_CHARS,
    MAX_TOKENS_BOUND,
    ConfigFileError,
    read_toml,
    strict_int,
)
from nexus.modules.gateway.providers.base import OUTPUT_CAP_PARAMS
from nexus.modules.gateway.providers.fake import FAKE_PROVIDER
from nexus.modules.gateway.providers.ollama import OLLAMA_PROVIDER

EXTERNAL_PROVIDERS: Final = frozenset({"groq", "gemini"})
# Providers that never leave the deployment: the offline fake, and Ollama (whose address settings
# restrict to local hosts, ADR-0030).
LOCAL_PROVIDERS: Final = frozenset({FAKE_PROVIDER, OLLAMA_PROVIDER})
SUPPORTED_PROVIDERS: Final = EXTERNAL_PROVIDERS | LOCAL_PROVIDERS
DEFAULT_OUTPUT_CAP_PARAM: Final = "max_completion_tokens"
MAX_MODELS: Final = 100
_REQUIRED: Final = ("alias", "provider", "model", "max_output_tokens")
_OPTIONAL: Final = (
    "verified_on", "output_cap_param", "temperature", "think", "tier", "timeout_seconds",
    "evidence_chaining", "context_window", "input_price_microusd_per_mtok",
    "output_price_microusd_per_mtok", "fallback",
)  # fmt: skip
MIN_CONTEXT_WINDOW: Final = 256
MAX_CONTEXT_WINDOW: Final = 10_000_000
MAX_PRICE_MICROUSD_PER_MTOK: Final = 1_000_000_000  # $1,000 per million tokens
MIN_ROUTE_TIMEOUT_SECONDS: Final = 1
MAX_ROUTE_TIMEOUT_SECONDS: Final = 600
TIER_STANDARD: Final = "standard"
TIER_QUALITY: Final = "quality"
TIERS: Final = frozenset({TIER_STANDARD, TIER_QUALITY})
_KEYS: Final = frozenset(_REQUIRED + _OPTIONAL)


@dataclass(frozen=True, slots=True)
class ModelRoute:
    alias: str
    provider: str
    model: str
    max_output_tokens: int
    verified_on: dt.date | None
    output_cap_param: str = DEFAULT_OUTPUT_CAP_PARAM
    temperature: bool = False
    # G2.11: Ollama's top-level ``think`` flag for hybrid reasoning models (e.g. Qwen3). None =
    # not sent, so the model's own default applies (every route before G2.11 behaves as before).
    think: bool | None = None
    # G2.12: "quality" routes need the workspace opt-in and can never be the default model.
    tier: str = TIER_STANDARD
    # G2.13: this route's total deadline (including the single permitted retry). None = the
    # gateway's global deadline, so every route configured before G2.13 behaves as before.
    timeout_seconds: float | None = None
    # G3.5 follow-up: a capability the operator declares for the model behind this route: it
    # reliably follows instructions that combine several sources. Document answers use the
    # "chained" prompt profile for such routes and the simpler standard one otherwise (measured:
    # the longer prompt helps a 14B model and hurts a 3B one). False = every route before this
    # option behaves as before.
    evidence_chaining: bool = False
    # Phase 2: declared metadata. The context window is informational (shown to clients). Prices
    # are micro-US-dollars per million tokens; None = unknown (an external route without
    # declared prices), so no cost is recorded for it. Local providers default to 0.
    context_window: int | None = None
    input_price_microusd_per_mtok: int | None = None
    output_price_microusd_per_mtok: int | None = None
    # Phase 2: the alias tried once when this route's provider fails before answering. Checked at
    # load time: exists, not itself, same or stricter privacy and tier (see parse_model_routes).
    fallback: str | None = None

    @property
    def priced(self) -> bool:
        return (
            self.input_price_microusd_per_mtok is not None
            and self.output_price_microusd_per_mtok is not None
        )

    def cost_nanousd(self, input_tokens: int | None, output_tokens: int | None) -> int | None:
        """The cost of provider-reported usage, in nano-US-dollars; None when unknown.

        tokens x micro-USD per million tokens = tokens x price / 10**6 micro-USD
        = tokens x price / 1000 nano-USD, rounded half up. Never estimated.
        """
        if input_tokens is None or output_tokens is None or not self.priced:
            return None
        assert self.input_price_microusd_per_mtok is not None  # noqa: S101 - priced
        assert self.output_price_microusd_per_mtok is not None  # noqa: S101 - priced
        total = (
            input_tokens * self.input_price_microusd_per_mtok
            + output_tokens * self.output_price_microusd_per_mtok
        )
        return (total + 500) // 1000

    @property
    def quality(self) -> bool:
        return self.tier == TIER_QUALITY

    @property
    def external(self) -> bool:
        """True when a request may leave this deployment for a third party.

        Fail closed: every provider is external unless it is listed in ``LOCAL_PROVIDERS`` (the
        offline fake and the deployment's own Ollama server). A provider added later is therefore
        behind the workspace opt-in without anyone remembering to list it.
        """
        return self.provider not in LOCAL_PROVIDERS


@dataclass(frozen=True, slots=True)
class ModelRoutes:
    routes: tuple[ModelRoute, ...] = ()

    def get(self, alias: str) -> ModelRoute | None:
        return next((r for r in self.routes if r.alias == alias), None)

    def providers(self) -> frozenset[str]:
        return frozenset(r.provider for r in self.routes)


def _flag(problems: list[str], where: str, data: Mapping[str, Any], key: str) -> bool:
    """An optional true/false key (default false)."""
    value = data.get(key, False)
    if not isinstance(value, bool):
        problems.append(f"{where}.{key}: must be true or false")
        return False
    return value


def _bounded(
    problems: list[str], where: str, data: Mapping[str, Any], key: str, bounds: tuple[int, int],
    *, default: int | None = None,
) -> int | None:  # fmt: skip
    """An optional integer key within ``bounds`` (floats and booleans refused)."""
    if key not in data:
        return default
    low, high = bounds
    value = strict_int(data[key])
    if value is None or not low <= value <= high:
        problems.append(f"{where}.{key}: must be a whole number from {low} to {high}")
        return default
    return value


@dataclass(frozen=True, slots=True)
class _Metadata:
    context_window: int | None
    input_price: int | None
    output_price: int | None
    fallback: str | None


def _metadata(
    problems: list[str], where: str, data: Mapping[str, Any], provider: object
) -> _Metadata:
    """Phase 2 route metadata: context window, prices and the fallback alias."""
    window = _bounded(
        problems, where, data, "context_window", (MIN_CONTEXT_WINDOW, MAX_CONTEXT_WINDOW)
    )
    default = 0 if provider in LOCAL_PROVIDERS else None
    prices = [
        _bounded(problems, where, data, key, (0, MAX_PRICE_MICROUSD_PER_MTOK), default=default)
        for key in ("input_price_microusd_per_mtok", "output_price_microusd_per_mtok")
    ]
    keys = ("input_price_microusd_per_mtok", "output_price_microusd_per_mtok")
    if (keys[0] in data) != (keys[1] in data):
        problems.append(f"{where}: declare both prices or neither")
    fallback = data.get("fallback")
    if fallback is not None and (not isinstance(fallback, str) or not ALIAS_RE.fullmatch(fallback)):
        problems.append(f"{where}.fallback: must be another route's alias")
        fallback = None
    return _Metadata(window, prices[0], prices[1], fallback)


def _route(problems: list[str], index: int, data: object) -> ModelRoute | None:  # noqa: PLR0912 - one check per field
    where = f"models[{index}]"
    if not isinstance(data, dict):
        problems.append(f"{where}: must be a table")
        return None
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        problems.append(f"{where}: unknown keys {unknown}")
    missing = [k for k in _REQUIRED if k not in data]
    if missing:
        problems.append(f"{where}: missing keys {missing}")
        return None
    before = len(problems)
    alias = data["alias"]
    if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
        problems.append(f"{where}.alias: must match {ALIAS_RE.pattern}")
    provider = data["provider"]
    if provider not in SUPPORTED_PROVIDERS:
        problems.append(
            f"{where}.provider: {provider!r} is not supported "
            f"(one of {sorted(SUPPORTED_PROVIDERS)})"
        )
    model = data["model"]
    if (
        not isinstance(model, str)
        or not 1 <= len(model) <= MAX_MODEL_CHARS
        or model != model.strip()
    ):
        problems.append(
            f"{where}.model: must be 1 to {MAX_MODEL_CHARS} characters without surrounding spaces"
        )
    elif provider != FAKE_PROVIDER and model.lower().startswith("placeholder"):
        problems.append(f"{where}.model: replace the placeholder with the provider's model id")
    cap = strict_int(data["max_output_tokens"])
    if cap is None or not 1 <= cap <= MAX_TOKENS_BOUND:
        problems.append(
            f"{where}.max_output_tokens: must be an integer from 1 to {MAX_TOKENS_BOUND}"
        )
    verified_on = data.get("verified_on")
    # tomllib gives datetime.date for a TOML date; a datetime (subclass) or a string is refused.
    if verified_on is not None and type(verified_on) is not dt.date:
        problems.append(f"{where}.verified_on: must be a date such as 2026-11-25")
    elif verified_on is None and provider not in LOCAL_PROVIDERS:
        problems.append(f"{where}.verified_on: required for an external provider")
    cap_param = data.get("output_cap_param", DEFAULT_OUTPUT_CAP_PARAM)
    if cap_param not in OUTPUT_CAP_PARAMS:
        problems.append(f"{where}.output_cap_param: must be one of {sorted(OUTPUT_CAP_PARAMS)}")
    temperature = data.get("temperature", False)
    if not isinstance(temperature, bool):
        problems.append(f"{where}.temperature: must be true or false")
    think = data.get("think")
    if think is not None and not isinstance(think, bool):
        problems.append(f"{where}.think: must be true or false")
    elif think is not None and provider != OLLAMA_PROVIDER:
        problems.append(f"{where}.think: only supported for the ollama provider")
    tier = data.get("tier", TIER_STANDARD)
    if tier not in TIERS:
        problems.append(f"{where}.tier: must be one of {sorted(TIERS)}")
    timeout = data.get("timeout_seconds")
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not MIN_ROUTE_TIMEOUT_SECONDS <= timeout <= MAX_ROUTE_TIMEOUT_SECONDS
    ):
        problems.append(
            f"{where}.timeout_seconds: must be a number from {MIN_ROUTE_TIMEOUT_SECONDS} to "
            f"{MAX_ROUTE_TIMEOUT_SECONDS}"
        )
    chaining = _flag(problems, where, data, "evidence_chaining")
    meta = _metadata(problems, where, data, provider)
    if len(problems) != before:
        return None
    assert cap is not None  # noqa: S101 - narrowed by the check above
    return ModelRoute(
        alias=alias,
        provider=provider,
        model=model,
        max_output_tokens=cap,
        verified_on=verified_on,
        output_cap_param=cap_param,
        temperature=temperature,
        think=think,
        tier=tier,
        timeout_seconds=float(timeout) if timeout is not None else None,
        evidence_chaining=chaining,
        context_window=meta.context_window,
        input_price_microusd_per_mtok=meta.input_price,
        output_price_microusd_per_mtok=meta.output_price,
        fallback=meta.fallback,
    )


def parse_model_routes(data: Mapping[str, Any], *, source: str = "model routes") -> ModelRoutes:
    """Validate a parsed routes document. Raises ConfigFileError listing every problem."""
    problems: list[str] = []
    unknown = sorted(set(data) - {"models"})
    if unknown:
        problems.append(f"unknown top-level keys {unknown}")
    raw = data.get("models")
    if not isinstance(raw, list) or not raw:
        problems.append("models: at least one [[models]] entry is required")
        raw = []
    elif len(raw) > MAX_MODELS:
        problems.append(f"models: more than {MAX_MODELS} entries")
    routes = [r for i, item in enumerate(raw) if (r := _route(problems, i, item))]
    seen: set[str] = set()
    for route in routes:
        if route.alias in seen:
            problems.append(f"duplicate alias {route.alias!r} (one alias, one provider)")
        seen.add(route.alias)
    by_alias = {r.alias: r for r in routes}
    for route in routes:
        if route.fallback is None:
            continue
        target = by_alias.get(route.fallback)
        if target is None or target is route:
            problems.append(f"{route.alias}.fallback: {route.fallback!r} is not another route")
        elif target.external and not route.external:
            # A local route must never fall back to a third party (privacy, ADR-0030).
            problems.append(f"{route.alias}.fallback: a local route cannot fall back to "
                            f"the external route {target.alias!r}")  # fmt: skip
        elif target.quality and not route.quality:
            problems.append(f"{route.alias}.fallback: a standard route cannot fall back to "
                            f"the quality route {target.alias!r}")  # fmt: skip
    if problems:
        raise ConfigFileError(source, problems)
    return ModelRoutes(tuple(routes))


def load_model_routes_file(path: Path) -> ModelRoutes:
    """Read and validate a local routes file (no network access)."""
    return parse_model_routes(read_toml(path), source=str(path))
