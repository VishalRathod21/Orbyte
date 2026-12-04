"""G2.7: the Ollama adapter, its local-only address, routes and gateway wiring (no sockets)."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from nexus.modules.gateway.errors import ProviderNotConfiguredError
from nexus.modules.gateway.model_routes import LOCAL_PROVIDERS, parse_model_routes
from nexus.modules.gateway.providers.base import (
    ChatMessage,
    ProviderMalformedResponseError,
    ProviderNotSentError,
    ProviderRejectedError,
    ProviderRequest,
    ProviderResult,
    ProviderTimeoutError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from nexus.modules.gateway.providers.ollama import CHAT_PATH, OLLAMA_PROVIDER, OllamaProvider
from nexus.modules.gateway.providers.openai_compatible import MAX_RESPONSE_BYTES, new_http_client
from nexus.modules.gateway.service import build_gateway_service
from tests.conftest import build_settings

SECRET = "the merger codename is BLUEFALCON"
REQUEST = ProviderRequest(
    model="llama3.2:3b",
    messages=(ChatMessage("system", "Rules."), ChatMessage("user", SECRET)),
    max_output_tokens=128,
    output_cap_param="max_completion_tokens",
)
Handler = Callable[[httpx.Request], Any]


def _ok(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "llama3.2:3b",
        "message": {"role": "assistant", "content": "An answer [S1]."},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 410,
        "eval_count": 9,
    }
    body.update(overrides)
    return body


def provider(handler: Handler, *, url: str = "http://ollama:11434") -> OllamaProvider:
    async def run(request: httpx.Request) -> httpx.Response:
        result = handler(request)
        response: httpx.Response = await result if asyncio.iscoroutine(result) else result
        return response

    client = new_http_client(connect_timeout=1, transport=httpx.MockTransport(run))
    return OllamaProvider(url, client=client, num_ctx=8192)


# ================================================================== requests


async def test_the_request_goes_to_the_fixed_path_with_a_local_payload() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok())

    result = await provider(handler).complete(REQUEST, time_left=30)
    (request,) = seen
    assert str(request.url) == "http://ollama:11434" + CHAT_PATH
    assert "authorization" not in request.headers  # no key exists
    body = json.loads(request.content)
    assert body == {
        "model": "llama3.2:3b",
        "messages": [{"role": "system", "content": "Rules."}, {"role": "user", "content": SECRET}],
        "stream": False,
        "options": {"num_predict": 128, "num_ctx": 8192},  # no temperature unless the route allows
    }
    assert (result.content, result.finish_reason) == ("An answer [S1].", "stop")
    assert (result.input_tokens, result.output_tokens, result.http_status) == (410, 9, 200)


async def test_temperature_brings_a_fixed_seed_for_repeatable_answers() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_ok())

    request = dataclasses.replace(REQUEST, temperature=0.0)
    await provider(handler).complete(request, time_left=30)
    assert seen[0]["options"] == {
        "num_predict": 128,
        "num_ctx": 8192,
        "temperature": 0.0,
        "seed": 0,
    }


def test_the_provider_is_local_and_has_no_key() -> None:
    p = provider(lambda r: httpx.Response(200, json=_ok()), url="http://127.0.0.1:11434/")
    assert (p.name, p.external) == (OLLAMA_PROVIDER, False)
    assert p.url == "http://127.0.0.1:11434/api/chat"


# ================================================================== answers


@pytest.mark.parametrize(
    ("reason", "expected"),
    [("stop", "stop"), ("length", "length"), ("load", "other"), (None, "other")],
)
async def test_finish_reasons_are_normalized(reason: str | None, expected: str) -> None:
    result = await provider(lambda r: httpx.Response(200, json=_ok(done_reason=reason))).complete(
        REQUEST, time_left=30
    )
    assert result.finish_reason == expected


async def test_missing_token_counts_are_both_unavailable() -> None:
    result = await provider(lambda r: httpx.Response(200, json=_ok(eval_count=None))).complete(
        REQUEST, time_left=30
    )
    assert (result.input_tokens, result.output_tokens) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        json.dumps([1, 2]).encode(),
        json.dumps(_ok(done=False)).encode(),  # a partial (streaming) answer
        json.dumps(_ok(message={"role": "assistant"})).encode(),
        json.dumps(_ok(message="text")).encode(),
        b"[" * 100_000,
    ],
    ids=["not-json", "list", "partial", "no-content", "message-string", "deep-nesting"],
)
async def test_malformed_answers_are_refused(body: bytes) -> None:
    with pytest.raises(ProviderMalformedResponseError):
        await provider(lambda r: httpx.Response(200, content=body)).complete(REQUEST, time_left=30)


async def test_an_oversized_answer_is_refused() -> None:
    big = b"x" * (MAX_RESPONSE_BYTES + 1)
    with pytest.raises(ProviderMalformedResponseError):
        await provider(lambda r: httpx.Response(200, content=big)).complete(REQUEST, time_left=30)


# ================================================================== failures


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, ProviderRejectedError), (400, ProviderRejectedError), (500, ProviderUnavailableError),
     (503, ProviderUnavailableError)],
)  # fmt: skip
async def test_server_errors_carry_no_server_text(status: int, error: type) -> None:
    body = {"error": f"model 'llama3.2:3b' not found; prompt was {SECRET}"}
    with pytest.raises(error) as raised:
        await provider(lambda r: httpx.Response(status, json=body)).complete(REQUEST, time_left=30)
    assert getattr(raised.value, "http_status", None) == status
    assert SECRET not in str(raised.value)


async def test_an_unreachable_server_is_not_sent_and_retryable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderNotSentError):
        await provider(refuse).complete(REQUEST, time_left=30)


async def test_a_read_timeout_is_ambiguous() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ProviderTimeoutError):
        await provider(slow).complete(REQUEST, time_left=30)


async def test_the_deadline_bounds_a_slow_model() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=_ok())

    with pytest.raises(ProviderTimeoutError):
        await provider(slow).complete(REQUEST, time_left=0.2)


async def test_a_broken_connection_after_sending_is_a_transport_error() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("closed", request=request)

    with pytest.raises(ProviderTransportError):
        await provider(broken).complete(REQUEST, time_left=30)


async def test_prompts_and_answers_are_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await provider(lambda r: httpx.Response(200, json=_ok())).complete(REQUEST, time_left=30)
    assert SECRET not in caplog.text
    assert "An answer" not in caplog.text


# ================================================================== configuration


@pytest.mark.parametrize(
    "url", ["http://ollama:11434", "http://127.0.0.1:11434", "http://localhost", "http://[::1]:1/"]
)
def test_local_ollama_addresses_are_accepted(url: str) -> None:
    assert build_settings(llm_ollama_url=url).llm_ollama_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://evil.example:11434", "https://ollama:11434", "http://ollama:11434/api/chat",
        "http://user:pass@ollama:11434", "http://ollama.evil.example", "http://127.0.0.1.nip.io",
        "http://10.0.0.5:11434", "ollama:11434", "http://ollama:11434\n",
    ],
)  # fmt: skip
def test_any_other_address_is_refused(url: str) -> None:
    with pytest.raises(ValidationError, match="NEXUS_LLM_OLLAMA_URL"):
        build_settings(llm_ollama_url=url)


def test_ollama_routes_are_local_and_need_no_verified_on() -> None:
    routes = parse_model_routes({"models": [
        {"alias": "local", "provider": "ollama", "model": "llama3.2:3b", "max_output_tokens": 512,
         "temperature": True},
        {"alias": "fast", "provider": "groq", "model": "vendor/m", "max_output_tokens": 64,
         "verified_on": dt.date(2026, 11, 25)},
    ]})  # fmt: skip
    local, fast = routes.get("local"), routes.get("fast")
    assert local is not None
    assert fast is not None
    assert local.external is False
    assert fast.external is True  # unchanged: external providers stay behind the opt-in
    assert {"fake", "ollama"} == LOCAL_PROVIDERS


def test_an_unknown_provider_is_still_refused_not_treated_as_local() -> None:
    with pytest.raises(Exception, match="not supported"):
        parse_model_routes({"models": [
            {"alias": "x", "provider": "ollama2", "model": "m", "max_output_tokens": 8},
        ]})  # fmt: skip


def _routes_file(tmp_path: Any) -> Any:
    path = tmp_path / "models.toml"
    path.write_text(
        '[[models]]\nalias = "local"\nprovider = "ollama"\nmodel = "llama3.2:3b"\n'
        "max_output_tokens = 256\ntemperature = true\n",
        encoding="utf-8",
    )
    return path


async def test_without_a_url_ollama_routes_are_not_configured(tmp_path: Any) -> None:
    """No URL: the provider is absent (503); no other provider is tried."""
    service = build_gateway_service(build_settings(llm_models_file=_routes_file(tmp_path)), None)  # type: ignore[arg-type]
    try:
        assert OLLAMA_PROVIDER not in service.providers
        assert set(service.providers) == set()  # in particular no external provider
        from nexus.modules.gateway.service import ChatCommand

        with pytest.raises(ProviderNotConfiguredError):
            await service.chat(
                None,  # type: ignore[arg-type]  # a local route never reads the privacy setting
                ChatCommand(model="local", messages=[ChatMessage("user", "hi")]),
                request_id="r1",
            )
    finally:
        await service.aclose()


async def test_with_a_url_the_ollama_provider_is_built_at_that_local_address(tmp_path: Any) -> None:
    settings = build_settings(
        llm_models_file=_routes_file(tmp_path), llm_ollama_url="http://ollama:11434",
        llm_ollama_num_ctx=4096,
    )  # fmt: skip
    service = build_gateway_service(settings, None)  # type: ignore[arg-type]
    try:
        p = service.providers[OLLAMA_PROVIDER]
        assert isinstance(p, OllamaProvider)
        assert p.url == "http://ollama:11434/api/chat"
        assert set(service.providers) == {OLLAMA_PROVIDER}
    finally:
        await service.aclose()


# ================================================================== num_thread (M7.2 F-7)


def test_num_thread_is_unset_by_default_and_bounded() -> None:
    assert build_settings().llm_ollama_num_thread is None
    assert build_settings(llm_ollama_num_thread=2).llm_ollama_num_thread == 2
    for bad in (0, -1, 257):
        with pytest.raises(ValidationError):
            build_settings(llm_ollama_num_thread=bad)


async def test_num_thread_is_sent_only_when_configured() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_ok())

    client = new_http_client(connect_timeout=1, transport=httpx.MockTransport(handler))
    p = OllamaProvider("http://ollama:11434", client=client, num_ctx=8192, num_thread=2)
    await p.complete(REQUEST, time_left=30)
    await provider(handler).complete(REQUEST, time_left=30)  # unset: not sent
    assert seen[0]["options"] == {"num_predict": 128, "num_ctx": 8192, "num_thread": 2}
    assert seen[1]["options"] == {"num_predict": 128, "num_ctx": 8192}


async def test_num_thread_is_sent_on_a_stream_too() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = json.dumps(
            {"message": {"role": "assistant", "content": "ok"}, "done": True, "done_reason": "stop",
             "prompt_eval_count": 1, "eval_count": 1},
        )  # fmt: skip
        return httpx.Response(200, content=body, headers={"content-type": "application/x-ndjson"})

    client = new_http_client(connect_timeout=1, transport=httpx.MockTransport(handler))
    p = OllamaProvider("http://ollama:11434", client=client, num_ctx=8192, num_thread=3)
    await _drain(p.stream(REQUEST, time_left=10))
    assert seen[0]["stream"] is True
    assert seen[0]["options"]["num_thread"] == 3


async def test_the_gateway_passes_the_num_thread_setting_to_the_provider(tmp_path: Any) -> None:
    for value in (None, 2):
        settings = build_settings(
            llm_models_file=_routes_file(tmp_path), llm_ollama_url="http://ollama:11434",
            llm_ollama_num_thread=value,
        )  # fmt: skip
        service = build_gateway_service(settings, None)  # type: ignore[arg-type]
        try:
            p = service.providers[OLLAMA_PROVIDER]
            assert isinstance(p, OllamaProvider)
            assert p._payload(REQUEST)["options"].get("num_thread") == value
        finally:
            await service.aclose()


# ================================================================== think (G2.11)


@pytest.mark.parametrize("think", [False, True])
async def test_a_route_think_setting_is_sent_top_level(think: bool) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_ok())

    request = dataclasses.replace(REQUEST, model="qwen3:14b", think=think, temperature=0.0)
    await provider(handler).complete(request, time_left=30)
    assert seen[0]["think"] is think
    assert "think" not in seen[0]["options"]  # Ollama's flag is top-level, not a sampler option
    assert seen[0]["options"]["num_predict"] == 128  # the whole budget is for the answer


async def test_without_a_think_setting_nothing_is_sent() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_ok())

    await provider(handler).complete(REQUEST, time_left=30)
    assert "think" not in seen[0]  # existing (Llama) routes behave exactly as before


async def test_returned_thinking_text_is_never_part_of_the_answer_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hidden = "secret reasoning about BLUEFALCON"

    def handler(request: httpx.Request) -> httpx.Response:
        message = {"role": "assistant", "content": "An answer [S1].", "thinking": hidden}
        return httpx.Response(200, json=_ok(message=message))

    caplog.set_level(logging.DEBUG)
    result = await provider(handler).complete(REQUEST, time_left=30)
    assert result.content == "An answer [S1]."
    assert hidden not in caplog.text


def test_think_is_parsed_per_route_and_defaults_to_unset() -> None:
    routes = parse_model_routes({"models": [
        {"alias": "qwen", "provider": "ollama", "model": "qwen3:14b", "max_output_tokens": 512,
         "think": False},
        {"alias": "local", "provider": "ollama", "model": "llama3.2:3b", "max_output_tokens": 512},
    ]})  # fmt: skip
    qwen, local = routes.get("qwen"), routes.get("local")
    assert qwen is not None
    assert local is not None
    assert (qwen.think, local.think) == (False, None)


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ({"provider": "ollama", "think": "no"}, "think: must be true or false"),
        ({"provider": "ollama", "think": 0}, "think: must be true or false"),
        ({"provider": "groq", "verified_on": dt.date(2026, 11, 25), "think": False},
         "think: only supported for the ollama provider"),
        ({"provider": "fake", "think": False}, "think: only supported for the ollama provider"),
    ],
)  # fmt: skip
def test_invalid_think_settings_are_refused(entry: dict[str, Any], problem: str) -> None:
    base = {"alias": "m", "model": "some-model", "max_output_tokens": 64}
    with pytest.raises(Exception, match=problem):
        parse_model_routes({"models": [{**base, **entry}]})


# ================================================================== streaming (Phase 3)


def _ndjson(*events: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(e).encode() + b"\n" for e in events)


async def _drain(stream: Any) -> list[Any]:
    return [item async for item in stream]


async def test_streaming_yields_deltas_then_the_result_with_reported_usage() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = _ndjson(
            {"message": {"role": "assistant", "content": "An "}, "done": False},
            {"message": {"role": "assistant", "content": "answer [S1]."}, "done": False},
            {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
             "prompt_eval_count": 410, "eval_count": 9},
        )  # fmt: skip
        return httpx.Response(200, content=body, headers={"content-type": "application/x-ndjson"})

    items = await _drain(provider(handler).stream(REQUEST, time_left=10))
    assert items[:2] == ["An ", "answer [S1]."]
    final = items[-1]
    assert isinstance(final, ProviderResult)
    assert (final.content, final.input_tokens, final.output_tokens) == ("An answer [S1].", 410, 9)
    assert seen[0]["stream"] is True
    assert seen[0]["options"]["num_ctx"] == 8192


async def test_a_stream_without_a_final_event_or_with_a_bad_line_is_malformed() -> None:
    def truncated(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_ndjson({"message": {"content": "partial"}, "done": False})
        )

    with pytest.raises(ProviderMalformedResponseError):
        await _drain(provider(truncated).stream(REQUEST, time_left=10))

    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json\n")

    with pytest.raises(ProviderMalformedResponseError):
        await _drain(provider(garbage).stream(REQUEST, time_left=10))


async def test_stream_errors_use_the_same_classes_and_never_relay_the_body() -> None:
    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text=f"model not found: {SECRET}")

    with pytest.raises(ProviderRejectedError) as rejected:
        await _drain(provider(missing).stream(REQUEST, time_left=10))
    assert SECRET not in str(rejected.value)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderNotSentError):
        await _drain(provider(refused).stream(REQUEST, time_left=10))
