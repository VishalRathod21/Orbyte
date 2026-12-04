"""OPT-IN live smoke tests against a real provider. Never run in CI or by default.

Skipped unless YOU set, in the shell that runs pytest:

    NEXUS_LIVE_LLM_SMOKE=1
    NEXUS_LLM_GROQ_API_KEY=...        and NEXUS_LIVE_LLM_GROQ_MODEL=<model id from your account>
    NEXUS_LLM_GEMINI_API_KEY=...      and NEXUS_LIVE_LLM_GEMINI_MODEL=<model id from your account>

Optional: NEXUS_LIVE_LLM_<PROVIDER>_OUTPUT_CAP_PARAM = max_completion_tokens (default) | max_tokens.
A provider with no key or no model id is skipped. No model id is stored in the repository.

    uv run pytest tests/live -q -rs -s

Same configuration as the application, nothing more trusting:

* The destination is the application's fixed endpoint for the provider. This file reads no URL
  from anywhere; there is nothing to override.
* The key comes from the application's own variable and passes the application's own check.
* The model id and output-cap field go through the application's routes-file validation.

What is sent: fixed, synthetic, harmless prompts. At most two requests per configured provider,
no retry loop. Never point this at confidential, sensitive or personal data: an unpaid Gemini
tier may use content to improve products and have it read by reviewers.

What these tests do NOT establish:

* A passing connectivity test says nothing about the output cap: a one-word answer fits any cap.
* The cap test reports one of three outcomes. Only "finish_reason = length" is evidence that the
  cap field was applied, and only for that model on that day. A short complete answer is
  reported as INCONCLUSIVE (skip), never as a pass.
* Token usage is printed as the provider reported it, or as "not reported". Counts are never
  estimated, and a provider that reports none does not fail the test.
* Nexus cannot tell whether your account is billing-enabled or whether the model is free. Check
  your provider console yourself before running this. A 429 is reported as a skip.
"""

from __future__ import annotations

import datetime as dt
import os

import pytest
from pydantic import SecretStr

from nexus.core.config import MIN_LLM_KEY_BYTES
from nexus.modules.gateway.model_routes import ModelRoute, parse_model_routes
from nexus.modules.gateway.providers.base import (
    ChatMessage,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderRequest,
    ProviderResult,
)
from nexus.modules.gateway.providers.openai_compatible import (
    PROVIDER_ENDPOINTS,
    OpenAICompatibleProvider,
    new_http_client,
)

PING_PROMPT = "This is an automated connectivity test. Reply with the single word: pong"
LONG_PROMPT = (
    "This is an automated test. Write the integers from 1 to 300 in order, separated by "
    "single spaces, with no other text."
)
PING_CAP = 256
SMALL_CAP = 16
# The long answer needs several hundred tokens; far more than this many characters under a
# 16-token cap means the cap was not applied.
CLEARLY_UNCAPPED_CHARS = 400

pytestmark = pytest.mark.skipif(
    os.environ.get("NEXUS_LIVE_LLM_SMOKE") != "1",
    reason="live provider smoke tests are opt-in: set NEXUS_LIVE_LLM_SMOKE=1 (module docstring)",
)


def _configured(name: str) -> tuple[SecretStr, ModelRoute]:
    """This provider's key and route, validated exactly as the application validates them."""
    prefix = name.upper()
    key = os.environ.get(f"NEXUS_LLM_{prefix}_API_KEY", "")
    model = os.environ.get(f"NEXUS_LIVE_LLM_{prefix}_MODEL", "")
    if not key or not model:
        pytest.skip(
            f"{name}: set NEXUS_LLM_{prefix}_API_KEY and NEXUS_LIVE_LLM_{prefix}_MODEL "
            "to include it"
        )
    assert len(key.encode()) >= MIN_LLM_KEY_BYTES, f"NEXUS_LLM_{prefix}_API_KEY is too short"
    entry: dict[str, object] = {
        "alias": "smoke",
        "provider": name,
        "model": model,
        "max_output_tokens": PING_CAP,
        "verified_on": dt.datetime.now(dt.UTC).date(),
    }
    cap_param = os.environ.get(f"NEXUS_LIVE_LLM_{prefix}_OUTPUT_CAP_PARAM")
    if cap_param is not None:
        entry["output_cap_param"] = cap_param
    (route,) = parse_model_routes({"models": [entry]}).routes  # raises on anything invalid
    return SecretStr(key), route


async def _ask(name: str, prompt: str, cap: int) -> tuple[ProviderResult, ModelRoute]:
    key, route = _configured(name)
    request = ProviderRequest(
        model=route.model,
        messages=(ChatMessage("user", prompt),),
        max_output_tokens=cap,
        output_cap_param=route.output_cap_param,
    )
    async with new_http_client(connect_timeout=5.0) as client:
        provider = OpenAICompatibleProvider(name, api_key=key, client=client)
        assert provider.url == PROVIDER_ENDPOINTS[name]
        try:
            return await provider.complete(request, time_left=60.0), route
        except ProviderRateLimitedError as exc:
            pytest.skip(f"{name}: rate limited by the provider (retry-after={exc.retry_after})")
        except ProviderRejectedError as exc:
            pytest.fail(
                f"{name}: the provider refused the request (HTTP {exc.http_status}). Likely "
                f"causes: a wrong model id, or it does not accept the field "
                f"{route.output_cap_param!r} "
                "(try the other NEXUS_LIVE_LLM_<PROVIDER>_OUTPUT_CAP_PARAM value)."
            )


def _usage(result: ProviderResult) -> str:
    if result.input_tokens is None or result.output_tokens is None:
        return "usage=not reported by the provider"
    return f"usage=(input {result.input_tokens}, output {result.output_tokens}) as reported"


def _report(name: str, what: str, result: ProviderResult, route: ModelRoute) -> None:
    print(  # noqa: T201 - reporting what the provider returned is the point
        f"\n[{name}] {what}: cap_field={route.output_cap_param} "
        f"finish_reason={result.finish_reason} {_usage(result)} "
        f"provider_request_id={'present' if result.provider_request_id else 'absent'} "
        f"content_chars={len(result.content)}"
    )


@pytest.mark.parametrize("name", sorted(PROVIDER_ENDPOINTS))
async def test_connectivity_one_synthetic_request(name: str) -> None:
    """Endpoint, key, model id and response shape. NOT evidence about the output cap."""
    result, route = await _ask(name, PING_PROMPT, PING_CAP)
    _report(name, "connectivity", result, route)
    assert result.http_status == 200
    assert result.finish_reason in {"stop", "length"}
    assert result.content.strip() or result.finish_reason == "length"


@pytest.mark.parametrize("name", sorted(PROVIDER_ENDPOINTS))
async def test_small_output_cap(name: str) -> None:
    """Ask for a long answer under a tiny cap and report what the provider did with the cap."""
    result, route = await _ask(name, LONG_PROMPT, SMALL_CAP)
    _report(name, f"small cap ({SMALL_CAP})", result, route)
    if result.finish_reason == "length":
        return  # the provider stopped at a length limit: evidence the cap field was applied
    reported_over = result.output_tokens is not None and result.output_tokens > SMALL_CAP * 4
    if reported_over or len(result.content) > CLEARLY_UNCAPPED_CHARS:
        pytest.fail(
            f"{name}: asked for at most {SMALL_CAP} output tokens via {route.output_cap_param!r} "
            f"but got a long, complete answer ({len(result.content)} characters, "
            f"{_usage(result)}). The cap field appears to be ignored for this model; "
            "try the other NEXUS_LIVE_LLM_<PROVIDER>_OUTPUT_CAP_PARAM value."
        )
    pytest.skip(
        f"{name}: INCONCLUSIVE. finish_reason={result.finish_reason!r} with a short answer "
        f"({len(result.content)} characters, {_usage(result)}): this neither shows nor rules out "
        "that the output cap is enforced."
    )
