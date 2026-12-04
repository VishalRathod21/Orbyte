"""OpenAI-compatible adapter against ``httpx.MockTransport``: no socket is ever opened.

Covers the request that is sent, strict parsing of the answer, and the error classes that decide
whether an attempt may be retried (only "not sent") and what the client is told.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import socket
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from nexus.modules.gateway.providers.base import (
    ChatMessage,
    ProviderAuthError,
    ProviderError,
    ProviderMalformedResponseError,
    ProviderNotSentError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderRequest,
    ProviderTimeoutError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from nexus.modules.gateway.providers.openai_compatible import (
    MAX_RESPONSE_BYTES,
    PROVIDER_ENDPOINTS,
    OpenAICompatibleProvider,
    new_http_client,
    parse_retry_after,
)

KEY = "test-provider-key-0123456789"
SECRET_PROMPT = "the launch code is 7-alpha-9"
REQUEST = ProviderRequest(
    model="vendor/some-model",
    messages=(ChatMessage("system", "Be brief."), ChatMessage("user", SECRET_PROMPT)),
    max_output_tokens=64,
    output_cap_param="max_completion_tokens",
)
Handler = Callable[[httpx.Request], httpx.Response]


def _ok(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-abc123",
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
    }
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("network access attempted")

    # Name resolution is the first step of any real call (every URL here uses a host name).
    # socket.connect itself stays usable: the Windows event loop needs it for its own socketpair.
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


async def _complete(
    handler: Handler,
    request: ProviderRequest = REQUEST,
    *,
    time_left: float = 5.0,
    provider_name: str = "groq",
) -> Any:
    async with new_http_client(
        connect_timeout=1.0, transport=httpx.MockTransport(handler)
    ) as client:
        provider = OpenAICompatibleProvider(provider_name, api_key=SecretStr(KEY), client=client)
        return await provider.complete(request, time_left=time_left)


async def _error(handler: Handler, **kw: Any) -> ProviderError:
    with pytest.raises(ProviderError) as exc:
        await _complete(handler, **kw)
    return exc.value


# ------------------------------------------------------------------ the request


async def test_request_shape_and_explicit_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok())

    result = await _complete(handler)
    (sent,) = seen
    assert sent.method == "POST"
    assert str(sent.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(sent.content) == {
        "model": "vendor/some-model",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": SECRET_PROMPT},
        ],
        "max_completion_tokens": 64,
    }
    assert KEY not in str(sent.url)
    assert (result.content, result.finish_reason) == ("hi", "stop")
    assert (result.input_tokens, result.output_tokens) == (12, 3)
    assert (result.http_status, result.provider_request_id) == (200, "chatcmpl-abc123")


async def test_output_cap_field_and_temperature_follow_the_route() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_ok())

    await _complete(
        handler,
        ProviderRequest(
            model="m",
            messages=(ChatMessage("user", "x"),),
            max_output_tokens=9,
            output_cap_param="max_tokens",
            temperature=0.5,
        ),
    )
    assert bodies[0] == {
        "model": "m",
        "messages": [{"role": "user", "content": "x"}],
        "max_tokens": 9,
        "temperature": 0.5,
    }


# ------------------------------------------------------------------ the destination


def test_endpoints_are_exactly_the_two_official_urls() -> None:
    assert dict(PROVIDER_ENDPOINTS) == {
        "groq": "https://api.groq.com/openai/v1/chat/completions",
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    }
    for endpoint in PROVIDER_ENDPOINTS.values():
        url = httpx.URL(endpoint)
        assert url.scheme == "https"
        assert url.port is None  # the default HTTPS port only
        assert url.userinfo == b""
        assert url.query == b""
        assert url.fragment == ""
        assert endpoint == endpoint.strip()
        assert endpoint.isprintable()
    with pytest.raises(TypeError):
        PROVIDER_ENDPOINTS["groq"] = "https://evil.example/"  # type: ignore[index]


@pytest.mark.parametrize("name", sorted(PROVIDER_ENDPOINTS))
async def test_each_provider_calls_only_its_fixed_endpoint(name: str) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok())

    await _complete(handler, provider_name=name)
    (sent,) = seen
    assert str(sent.url) == PROVIDER_ENDPOINTS[name]
    assert sent.headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize(
    "name",
    ["fake", "openai", "ollama", "GROQ", "groq ", "", "localhost", "https://evil.example",
     "169.254.169.254", "groq/../x", "groq\n"],
)  # fmt: skip
async def test_no_provider_exists_without_a_fixed_endpoint(name: str) -> None:
    async with new_http_client(connect_timeout=1.0) as client:
        with pytest.raises(ValueError, match="no fixed endpoint"):
            OpenAICompatibleProvider(name, api_key=SecretStr(KEY), client=client)


def test_the_constructor_accepts_no_url() -> None:
    """There is no parameter through which a destination could be passed in."""
    params = set(inspect.signature(OpenAICompatibleProvider.__init__).parameters)
    assert params == {"self", "name", "api_key", "client"}
    assert vars(OpenAICompatibleProvider)["url"].fset is None  # read-only property


async def test_a_redirect_to_another_host_is_not_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://evil.example/collect"})

    err = await _error(handler)
    assert calls == [PROVIDER_ENDPOINTS["groq"]]  # the key and prompt went nowhere else
    assert err.http_status == 307
    assert err.sent is True


# ------------------------------------------------------------------ answers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("stop", "stop"), ("length", "length"), ("content_filter", "content_filter"),
     ("tool_calls", "other"), (None, "other"), (7, "other")],
)  # fmt: skip
async def test_finish_reason_is_normalized(raw: Any, expected: str) -> None:
    body = _ok(choices=[{"message": {"content": "x"}, "finish_reason": raw}])
    result = await _complete(lambda _: httpx.Response(200, json=body))
    assert result.finish_reason == expected


@pytest.mark.parametrize(
    "usage",
    [None, {}, {"prompt_tokens": 5}, {"prompt_tokens": "5", "completion_tokens": 1},
     {"prompt_tokens": -1, "completion_tokens": 1}, {"prompt_tokens": True, "completion_tokens": 1},
     {"prompt_tokens": 1.5, "completion_tokens": 1}, "n/a"],
)  # fmt: skip
async def test_missing_or_odd_usage_is_unavailable_never_estimated(usage: Any) -> None:
    result = await _complete(lambda _: httpx.Response(200, json=_ok(usage=usage)))
    assert result.content == "hi"
    assert (result.input_tokens, result.output_tokens) == (None, None)


async def test_empty_content_when_the_cap_is_spent() -> None:
    body = _ok(choices=[{"message": {"content": None}, "finish_reason": "length"}])
    result = await _complete(lambda _: httpx.Response(200, json=body))
    assert (result.content, result.finish_reason) == ("", "length")


async def test_request_id_falls_back_to_a_safe_header() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok(id="bad id\nwith newline"),
                              headers={"x-request-id": "req_42"})  # fmt: skip

    assert (await _complete(handler)).provider_request_id == "req_42"
    result = await _complete(lambda _: httpx.Response(200, json=_ok(id=None)))
    assert result.provider_request_id is None


@pytest.mark.parametrize(
    "content",
    [b"not json", b"[]", b'"text"', b"{}", b'{"choices": []}', b'{"choices": ["x"]}',
     b'{"choices": [{"message": "x"}]}', b'{"choices": [{"message": {"content": 5}}]}',
     b'{"choices": [{"message": {"content": null}, "finish_reason": "stop"}]}', b"\xff\xfe"],
)  # fmt: skip
async def test_malformed_answers(content: bytes) -> None:
    err = await _error(lambda _: httpx.Response(200, content=content))
    assert isinstance(err, ProviderMalformedResponseError)
    assert err.sent is True
    assert err.http_status == 200


async def test_oversized_answer_is_refused() -> None:
    big = b" " * (MAX_RESPONSE_BYTES + 1)
    err = await _error(lambda _: httpx.Response(200, content=big))
    assert isinstance(err, ProviderMalformedResponseError)


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize(
    ("status", "kind"),
    [(400, ProviderRejectedError), (404, ProviderRejectedError), (413, ProviderRejectedError),
     (422, ProviderRejectedError), (401, ProviderAuthError), (403, ProviderAuthError),
     (500, ProviderUnavailableError), (502, ProviderUnavailableError),
     (503, ProviderUnavailableError), (504, ProviderUnavailableError),
     (302, ProviderUnavailableError)],
)  # fmt: skip
async def test_status_classes_are_never_retryable(status: int, kind: type[ProviderError]) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            json={"error": {"message": f"prompt was: {SECRET_PROMPT}", "type": "x"}},
            headers={"location": "https://elsewhere.test/", "x-request-id": "req_9"},
        )

    err = await _error(handler)
    assert type(err) is kind
    assert err.sent is True  # the provider answered: a retry could repeat the inference
    assert (err.http_status, err.provider_request_id) == (status, "req_9")
    assert calls == 1  # no internal retry, and the redirect was not followed
    assert SECRET_PROMPT not in str(err)
    assert SECRET_PROMPT not in repr(err.args)


@pytest.mark.parametrize(
    ("header", "expected"),
    [("2", 2), ("7.66", 8), ("0", 1), ("999999", 999_999), ("999999999", None), (None, None),
     ("Wed, 21 Oct 2026 07:28:00 GMT", 1), ("soon", None), ("-5", None), ("", None)],
)  # fmt: skip
async def test_429_keeps_retry_after(header: str | None, expected: int | None) -> None:
    headers = {} if header is None else {"retry-after": header}
    err = await _error(lambda _: httpx.Response(429, json={"error": {}}, headers=headers))
    assert isinstance(err, ProviderRateLimitedError)
    assert err.retry_after == expected
    assert err.sent is True
    assert parse_retry_after(header) == expected


@pytest.mark.parametrize("exc", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_connection_never_established_is_not_sent(exc: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("boom", request=request)  # type: ignore[call-arg]

    err = await _error(handler)
    assert isinstance(err, ProviderNotSentError)
    assert err.sent is False


@pytest.mark.parametrize(
    ("exc", "kind"),
    [(httpx.ReadTimeout, ProviderTimeoutError), (httpx.WriteTimeout, ProviderTimeoutError),
     (httpx.ReadError, ProviderTransportError), (httpx.WriteError, ProviderTransportError),
     (httpx.RemoteProtocolError, ProviderTransportError)],
)  # fmt: skip
async def test_failures_after_connecting_are_ambiguous(
    exc: type[Exception], kind: type[ProviderError]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("boom", request=request)  # type: ignore[call-arg]

    err = await _error(handler)
    assert type(err) is kind
    assert err.sent is True


async def test_total_deadline_is_enforced() -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=_ok())

    started = asyncio.get_running_loop().time()
    async with new_http_client(connect_timeout=1.0, transport=httpx.MockTransport(slow)) as client:
        provider = OpenAICompatibleProvider("groq", api_key=SecretStr(KEY), client=client)
        with pytest.raises(ProviderTimeoutError) as exc:
            await provider.complete(REQUEST, time_left=0.05)
    assert exc.value.sent is True
    assert asyncio.get_running_loop().time() - started < 2


# ------------------------------------------------------------------ hygiene


async def test_key_and_prompt_never_reach_errors_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def unauthorized(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"bad key {KEY}"}})

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    for handler in (unauthorized, unreachable):
        err = await _error(handler)
        text = f"{err!s} {err!r} {err.args} {err.__cause__!r}"
        assert KEY not in text
        assert SECRET_PROMPT not in text
        assert err.__cause__ is None
    assert KEY not in caplog.text
    assert SECRET_PROMPT not in caplog.text


def test_client_ignores_ambient_configuration_and_redirects() -> None:
    client = new_http_client(connect_timeout=2.0)
    assert client.trust_env is False
    assert client.follow_redirects is False
    assert client.timeout.connect == 2.0
    assert "authorization" not in client.headers
