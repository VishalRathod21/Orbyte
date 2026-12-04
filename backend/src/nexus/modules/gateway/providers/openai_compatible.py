"""One adapter for providers with an OpenAI-compatible Chat Completions endpoint (ADR-0024).

Serves Groq and Gemini at the fixed endpoints in ``PROVIDER_ENDPOINTS``. Only the subset both
document is used: a ``POST`` with ``Authorization: Bearer <key>`` and a JSON body of ``model``,
``messages``, one output-cap field and, when the route allows it, ``temperature``.

Rules that protect the caller:

* **The destination is a constant.** No setting, routes-file key, tenant setting or request field
  can change the host, port, scheme or path a key and a prompt are sent to. A provider name
  without an entry in ``PROVIDER_ENDPOINTS`` can't be constructed.

* The key is passed explicitly per call. Ambient settings are ignored (``trust_env=False``): no
  proxy variables, no ``.netrc``.
* Redirects are never followed, so the key and the prompt can't be forwarded to another host.
* The response body is size-capped and parsed strictly. Provider error text is discarded, because
  it can echo prompt content; only the HTTP status decides the error class.
* A failure is "not sent" (retryable) only when no connection was established. Everything after
  that is ambiguous and is never retried.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import re
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from types import MappingProxyType
from typing import Any, Final

import httpx
from pydantic import SecretStr

from nexus.modules.gateway.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderInvalidStatusError,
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

# The only destinations this adapter can reach: HTTPS, official host, default port, exact path.
PROVIDER_ENDPOINTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "groq": "https://api.groq.com/openai/v1/chat/completions",
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    }
)
MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024
MIN_HTTP_STATUS: Final = 100
MAX_HTTP_STATUS: Final = 599
MAX_TOKEN_COUNT: Final = 100_000_000
# A longer wait than this is not relayed at all (the header is omitted). It is never shortened:
# telling a client to come back sooner than the provider said would be wrong.
MAX_RETRY_AFTER_SECONDS: Final = 31 * 24 * 3600
_REQUEST_ID_RE: Final = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_RETRY_AFTER_SECONDS_RE: Final = re.compile(r"[0-9]{1,9}(\.[0-9]{1,6})?")
# RFC 9110 IMF-fixdate only, e.g. "Wed, 21 Oct 2026 07:28:00 GMT".
_RETRY_AFTER_DATE_RE: Final = re.compile(
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} "
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4} "
    r"[0-9]{2}:[0-9]{2}:[0-9]{2} GMT"
)
_FINISH_REASONS: Final = frozenset({"stop", "length", "content_filter"})
# Failures raised before any request byte is written: connecting, or waiting for a pool slot.
_NOT_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def new_http_client(
    *, connect_timeout: float, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """The process-wide client for provider calls. Tests pass a ``MockTransport``."""
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(60.0, connect=connect_timeout),
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
        headers={"User-Agent": "nexus-gateway"},
    )


def parse_retry_after(value: str | None, *, now: dt.datetime | None = None) -> int | None:
    """A provider's ``Retry-After`` as whole seconds from now, or None when it can't be trusted.

    Accepts the two standard forms (RFC 9110): delta-seconds (Groq also sends decimals, which are
    rounded up) and an IMF-fixdate. The value is never shortened: a wait longer than
    ``MAX_RETRY_AFTER_SECONDS`` yields None, so no misleading header is relayed. Anything else,
    including duration strings such as ``2m59.56s``, is None. A zero or past value becomes 1.
    """
    if value is None:
        return None
    text = value.strip(" \t")
    if _RETRY_AFTER_SECONDS_RE.fullmatch(text):
        seconds = math.ceil(float(text))
    elif _RETRY_AFTER_DATE_RE.fullmatch(text):
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None  # a well-formed string naming an impossible date, e.g. 30 Feb
        current = now if now is not None else dt.datetime.now(dt.UTC)
        seconds = math.ceil((when - current).total_seconds())
    else:
        return None
    if seconds > MAX_RETRY_AFTER_SECONDS:
        return None
    return max(1, seconds)


def _safe_id(value: object) -> str | None:
    return value if isinstance(value, str) and _REQUEST_ID_RE.fullmatch(value) else None


def _token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_TOKEN_COUNT else None


def _parse_completion(raw: bytes, *, status: int, header_id: str | None) -> ProviderResult:
    malformed = ProviderMalformedResponseError(http_status=status, provider_request_id=header_id)
    try:
        body: Any = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        # RecursionError: a body nested deeper than the parser's limit. Still just a bad answer.
        raise malformed from None
    if not isinstance(body, dict):
        raise malformed
    request_id = _safe_id(body.get("id")) or header_id
    malformed.provider_request_id = request_id
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise malformed
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise malformed
    raw_reason = choices[0].get("finish_reason")
    finish_reason = raw_reason if raw_reason in _FINISH_REASONS else "other"
    content = message.get("content")
    if content is None and finish_reason == "length":
        content = ""  # the output cap was spent before any visible text
    if not isinstance(content, str):
        raise malformed
    usage = body.get("usage")
    input_tokens = output_tokens = None
    if isinstance(usage, dict):
        input_tokens = _token_count(usage.get("prompt_tokens"))
        output_tokens = _token_count(usage.get("completion_tokens"))
    if input_tokens is None or output_tokens is None:
        input_tokens = output_tokens = None  # both or neither
    return ProviderResult(
        content=content,
        finish_reason=finish_reason,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        http_status=status,
        provider_request_id=request_id,
    )


def _status_error(status: int, headers: httpx.Headers, request_id: str | None) -> ProviderError:
    if not MIN_HTTP_STATUS <= status <= MAX_HTTP_STATUS:
        # Not an HTTP status at all: the number is dropped, never recorded or relayed.
        return ProviderInvalidStatusError(provider_request_id=request_id)
    if status == 429:
        return ProviderRateLimitedError(
            http_status=status,
            retry_after=parse_retry_after(headers.get("retry-after")),
            provider_request_id=request_id,
        )
    if status in {401, 403}:
        return ProviderAuthError(http_status=status, provider_request_id=request_id)
    if 400 <= status < 500:
        return ProviderRejectedError(http_status=status, provider_request_id=request_id)
    # 5xx, and anything unexpected (1xx, 3xx: redirects are not followed).
    return ProviderUnavailableError(http_status=status, provider_request_id=request_id)


class OpenAICompatibleProvider:
    """An external provider reached over HTTPS. Never used without the workspace opt-in."""

    external = True

    def __init__(self, name: str, *, api_key: SecretStr, client: httpx.AsyncClient) -> None:
        if name not in PROVIDER_ENDPOINTS:
            raise ValueError(f"no fixed endpoint for provider {name!r}")
        self.name = name
        self._url = PROVIDER_ENDPOINTS[name]
        self._api_key = api_key
        self._client = client

    @property
    def url(self) -> str:
        """The fixed endpoint this provider calls (read-only)."""
        return self._url

    def _payload(self, request: ProviderRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            request.output_cap_param: request.max_output_tokens,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        return payload

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        headers = {"Authorization": f"Bearer {self._api_key.get_secret_value()}"}
        try:
            async with asyncio.timeout(time_left):
                return await self._call(self._payload(request), headers, time_left)
        except ProviderError:
            raise
        except _NOT_SENT:
            raise ProviderNotSentError() from None
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderTimeoutError() from None
        except httpx.HTTPError:
            raise ProviderTransportError() from None

    async def _call(
        self, payload: dict[str, Any], headers: dict[str, str], time_left: float
    ) -> ProviderResult:
        async with self._client.stream(
            "POST",
            self._url,
            json=payload,
            headers=headers,
            timeout=httpx.Timeout(
                time_left, connect=min(time_left, self._client.timeout.connect or 5)
            ),
        ) as response:
            status = response.status_code
            header_id = _safe_id(response.headers.get("x-request-id"))
            if not 200 <= status < 300:
                raise _status_error(status, response.headers, header_id)
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise ProviderMalformedResponseError(
                        http_status=status, provider_request_id=header_id
                    )
                chunks.append(chunk)
        return _parse_completion(b"".join(chunks), status=status, header_id=header_id)
