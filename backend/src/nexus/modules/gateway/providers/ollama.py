"""Local inference through an Ollama server (task G2.7, ADR-0030).

Calls Ollama's native ``POST /api/chat`` with ``stream: false``. The server runs inside the
deployment: in Compose an ``ollama`` service on an internal network with no route out
(``llm_net``). Rules that keep it local:

* **The destination is restricted.** ``NEXUS_LLM_OLLAMA_URL`` is validated by settings to be
  ``http://`` on ``ollama``, ``localhost``, ``127.0.0.1`` or ``[::1]`` with no credentials, path or
  query; the path ``/api/chat`` is a constant. No routes-file key, tenant setting or request field
  can change it, so a prompt can't be sent to another host.
* **It is local**, so it works in a workspace without the external-inference opt-in; there is no
  API key. If the server is down or the model is missing, the request fails (503-class or
  502-class gateway errors): there is never a fallback to an external provider.
* Same transport discipline as the external adapter: no proxies from the environment, no
  redirects, a size-capped body, server error text discarded (it can echo prompt content).
* ``options.num_ctx`` is always sent: Ollama's default context window is smaller than a grounded
  prompt and it truncates silently. ``options.num_thread`` is sent only when
  ``NEXUS_LLM_OLLAMA_NUM_THREAD`` is set (M7.2 F-7): Ollama sizes its runner from the host's CPU
  count, not the container's cpuset, and oversubscribes a small cpuset. ``temperature`` (and a
  fixed ``seed``, for repeatable answers) is sent only when the route allows a temperature.
* ``think`` (G2.11) is sent only when the route sets it (``think = false`` for a hybrid reasoning
  model such as Qwen3, so the output budget goes to the answer, not to reasoning text). Routes
  without it send nothing, so the model's default is unchanged. Any ``message.thinking`` text the
  server returns is ignored: never part of the answer, never logged.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Final

import httpx

from nexus.modules.gateway.providers.base import (
    ProviderError,
    ProviderMalformedResponseError,
    ProviderNotSentError,
    ProviderRequest,
    ProviderResult,
    ProviderTimeoutError,
    ProviderTransportError,
    StreamItem,
)
from nexus.modules.gateway.providers.openai_compatible import (
    MAX_RESPONSE_BYTES,
    _status_error,
    _token_count,
)

OLLAMA_PROVIDER: Final = "ollama"
CHAT_PATH: Final = "/api/chat"
TAGS_PATH: Final = "/api/tags"  # the health probe (Phase 2)
DEFAULT_SEED: Final = 0
_FINISH_REASONS: Final = {"stop": "stop", "length": "length"}
_NOT_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _stream_event(line: str, status: int) -> dict[str, Any]:
    """One NDJSON line of a streamed answer, checked for the fields used."""
    try:
        event: Any = json.loads(line)
    except (ValueError, RecursionError):
        raise ProviderMalformedResponseError(http_status=status) from None
    message = event.get("message") if isinstance(event, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("content", ""), str):
        raise ProviderMalformedResponseError(http_status=status)
    message.setdefault("content", "")
    return event  # type: ignore[no-any-return]


def _parse(raw: bytes, *, status: int) -> ProviderResult:
    malformed = ProviderMalformedResponseError(http_status=status)
    try:
        body: Any = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise malformed from None
    if not isinstance(body, dict) or body.get("done") is not True:
        raise malformed  # a partial (streamed) or unexpected answer
    message = body.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise malformed
    input_tokens = _token_count(body.get("prompt_eval_count"))
    output_tokens = _token_count(body.get("eval_count"))
    if input_tokens is None or output_tokens is None:
        input_tokens = output_tokens = None  # both or neither
    return ProviderResult(
        content=message["content"],
        finish_reason=_FINISH_REASONS.get(str(body.get("done_reason")), "other"),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        http_status=status,
    )


class OllamaProvider:
    """A model served by Ollama inside the deployment. Never external.

    It is never chosen *instead of* an external route. A route may name an Ollama route as its
    explicit fallback (Phase 2, ADR-0041); the reverse is refused when the routes file loads.
    """

    name = OLLAMA_PROVIDER
    external = False

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient,
        num_ctx: int,
        num_thread: int | None = None,
    ) -> None:
        # base_url is validated by Settings (local hosts only); only the fixed path is appended.
        self._url = base_url.rstrip("/") + CHAT_PATH
        self._client = client
        self._num_ctx = num_ctx
        self._num_thread = num_thread

    @property
    def url(self) -> str:
        return self._url

    async def probe(self, *, wait_seconds: float = 3.0) -> bool:
        """Whether the local server answers its model list (Phase 2 health view). No content."""
        tags = self._url[: -len(CHAT_PATH)] + TAGS_PATH
        try:
            response = await self._client.get(tags, timeout=wait_seconds)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    def _payload(self, request: ProviderRequest) -> dict[str, Any]:
        options: dict[str, Any] = {"num_predict": request.max_output_tokens,
                                   "num_ctx": self._num_ctx}  # fmt: skip
        if self._num_thread is not None:
            options["num_thread"] = self._num_thread
        if request.temperature is not None:
            options["temperature"] = request.temperature
            options["seed"] = DEFAULT_SEED
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "stream": False,
            "options": options,
        }
        if request.think is not None:
            payload["think"] = request.think
        return payload

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        try:
            async with asyncio.timeout(time_left):
                return await self._call(self._payload(request), time_left)
        except ProviderError:
            raise
        except _NOT_SENT:
            raise ProviderNotSentError() from None
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderTimeoutError() from None
        except httpx.HTTPError:
            raise ProviderTransportError() from None

    async def stream(
        self, request: ProviderRequest, *, time_left: float
    ) -> AsyncIterator[StreamItem]:
        """Phase 3: Ollama's NDJSON stream; text deltas, then the final result with usage.

        Ollama cancels generation when the connection closes, so closing this generator (a
        client that disconnected) stops the model too. Same size cap and error discipline as
        ``complete``; ``message.thinking`` is ignored.
        """
        payload = {**self._payload(request), "stream": True}
        received = False
        try:
            async with asyncio.timeout(time_left):
                async with self._client.stream(
                    "POST",
                    self._url,
                    json=payload,
                    timeout=httpx.Timeout(
                        time_left, connect=min(time_left, self._client.timeout.connect or 5)
                    ),
                ) as response:
                    status = response.status_code
                    if not 200 <= status < 300:
                        raise _status_error(status, response.headers, None)
                    parts: list[str] = []
                    size = 0
                    async for line in response.aiter_lines():
                        received = True
                        size += len(line)
                        if size > MAX_RESPONSE_BYTES:
                            raise ProviderMalformedResponseError(http_status=status)
                        if not line.strip():
                            continue
                        event = _stream_event(line, status)
                        delta = event["message"]["content"]
                        if delta:
                            parts.append(delta)
                            yield delta
                        if event.get("done") is True:
                            yield _parse(
                                json.dumps({**event, "message": {
                                    "role": "assistant", "content": "".join(parts)}}).encode(),
                                status=status,
                            )  # fmt: skip
                            return
                    raise ProviderMalformedResponseError(http_status=status)  # no final event
        except ProviderError:
            raise
        except _NOT_SENT:
            raise ProviderNotSentError() from None
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderTimeoutError() from None
        except httpx.HTTPError:
            raise (ProviderTransportError() if received else ProviderNotSentError()) from None

    async def _call(self, payload: dict[str, Any], time_left: float) -> ProviderResult:
        async with self._client.stream(
            "POST",
            self._url,
            json=payload,
            timeout=httpx.Timeout(
                time_left, connect=min(time_left, self._client.timeout.connect or 5)
            ),
        ) as response:
            status = response.status_code
            if not 200 <= status < 300:
                # 404 = model not pulled; 5xx = server or model failure. No body is relayed.
                raise _status_error(status, response.headers, None)
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise ProviderMalformedResponseError(http_status=status)
                chunks.append(chunk)
        return _parse(b"".join(chunks), status=status)
