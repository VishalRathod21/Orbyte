"""A minimal Model Context Protocol client: Streamable HTTP transport, tools only (Phase 6).

The MCP SDK is not installed (downloads need the owner's approval), so this implements the small
part Nexus uses, on httpx, from the published specification (protocol revision 2025-06-18):

* ``initialize`` (then the ``notifications/initialized`` notification), keeping the server's
  ``Mcp-Session-Id`` and sending ``MCP-Protocol-Version`` on later requests;
* ``tools/list`` (with pagination) and ``tools/call``;
* responses as ``application/json`` or as a ``text/event-stream`` carrying the JSON-RPC response.

Hard limits, whatever the server does: a deadline per call, a maximum response size, a maximum
number of listed tools and pages. The client never follows redirects (a server cannot send it
elsewhere) and sends credentials only to the configured URL. It never executes anything: callers
decide which tool may be called with which arguments.
"""

from __future__ import annotations

import contextlib
import itertools
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

import httpx

PROTOCOL_VERSION: Final = "2025-06-18"
MAX_RESPONSE_BYTES: Final = 1_000_000
MAX_TOOLS: Final = 200
MAX_PAGES: Final = 10
CLIENT_INFO: Final = {"name": "nexus", "version": "1"}
# Milestone 2.2: where an approved call's idempotency key travels (MCP request ``_meta``).
IDEMPOTENCY_META_KEY: Final = "io.nexus/idempotency-key"


class MCPError(Exception):
    """Any failure talking to an MCP server. ``code`` is safe to store and show.

    ``sent`` (Milestone 2.2): True when the request may have reached the server and been acted
    on, but no answer confirms what happened (a timeout or a dropped connection after sending, a
    5xx, an unreadable response). False when the server certainly did not act on it: the
    connection was never made, or the server answered with a refusal (redirect, 4xx, JSON-RPC
    error). For ``tools/call`` this separates "not executed" from "outcome unknown"."""

    def __init__(self, code: str, detail: str = "", *, sent: bool = False) -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.sent = sent


@dataclass(frozen=True, slots=True)
class RemoteTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool  # the server's ``annotations.readOnlyHint`` (a hint, never trusted alone)
    title: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResult:
    text: str
    is_error: bool
    truncated: bool = False


@dataclass(slots=True)
class MCPSession:
    url: str
    headers: dict[str, str]
    timeout: float
    client: httpx.AsyncClient
    session_id: str | None = None
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            **self.headers,
        }
        if self.session_id is not None:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    async def _post(self, payload: Mapping[str, Any]) -> httpx.Response:
        try:
            request = self.client.build_request(
                "POST", self.url, json=payload, headers=self._request_headers(),
                timeout=self.timeout,
            )  # fmt: skip
            response = await self.client.send(request, stream=True, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # No connection: nothing was sent.
            raise MCPError("tool_server_unreachable") from None
        except httpx.TimeoutException:
            raise MCPError("tool_server_timeout", sent=True) from None
        except httpx.HTTPError:
            raise MCPError("tool_server_unreachable", sent=True) from None
        return response

    async def _read(self, response: httpx.Response) -> bytes:
        body = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise MCPError("tool_server_response_too_large", sent=True)
        except httpx.TimeoutException:
            raise MCPError("tool_server_timeout", sent=True) from None
        except httpx.HTTPError:
            raise MCPError("tool_server_unreachable", sent=True) from None
        finally:
            await response.aclose()
        return bytes(body)

    async def request(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        request_id = next(self._ids)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = dict(params)
        response = await self._post(payload)
        if response.status_code in (301, 302, 303, 307, 308):
            await response.aclose()
            raise MCPError("tool_server_redirected")
        if response.status_code == 404 and self.session_id is not None:
            await response.aclose()
            raise MCPError("tool_server_session_expired")
        if response.status_code >= 400:
            await response.aclose()
            # 4xx: the server refused the request. 5xx: it may have acted on it before failing.
            raise MCPError("tool_server_error", f"HTTP {response.status_code}",
                           sent=response.status_code >= 500)  # fmt: skip
        if method == "initialize":
            self.session_id = response.headers.get("mcp-session-id") or None
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        body = await self._read(response)
        try:
            message = _from_body(body, content_type, request_id)
        except MCPError as exc:  # an answer came back but cannot be read
            raise MCPError(exc.code, sent=True) from None
        if "error" in message:
            error = message["error"] if isinstance(message["error"], dict) else {}
            raise MCPError("tool_server_rejected", str(error.get("message", ""))[:200])
        return message.get("result")

    async def notify(self, method: str) -> None:
        response = await self._post({"jsonrpc": "2.0", "method": method})
        await response.aclose()
        if response.status_code >= 400:
            raise MCPError("tool_server_error", f"HTTP {response.status_code}")

    async def initialize(self) -> dict[str, Any]:
        result = await self.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
        )
        if not isinstance(result, dict):
            raise MCPError("tool_server_protocol_error", "initialize")
        if "tools" not in (result.get("capabilities") or {}):
            raise MCPError("tool_server_has_no_tools")
        await self.notify("notifications/initialized")
        return result

    async def list_tools(self) -> list[RemoteTool]:
        tools: list[RemoteTool] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                raise MCPError("tool_server_protocol_error", "tools/list")
            for item in result["tools"]:
                tool = _remote_tool(item)
                if tool is not None:
                    tools.append(tool)
                if len(tools) >= MAX_TOOLS:
                    return tools
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return tools
        return tools

    async def call_tool(
        self, name: str, arguments: Mapping[str, Any], *, max_chars: int,
        idempotency_key: str | None = None,
    ) -> ToolResult:  # fmt: skip
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments)}
        if idempotency_key is not None:  # Milestone 2.2: servers declared idempotent only
            params["_meta"] = {IDEMPOTENCY_META_KEY: idempotency_key}
        result = await self.request("tools/call", params)
        if not isinstance(result, dict):
            raise MCPError("tool_server_protocol_error", "tools/call", sent=True)
        parts: list[str] = []
        for item in result.get("content") or []:
            # Text only: images, audio and embedded resources are not passed to the model.
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        text = "\n".join(parts)
        truncated = len(text) > max_chars
        return ToolResult(text[:max_chars], bool(result.get("isError")), truncated)

    async def close(self) -> None:
        if self.session_id is None:
            return
        # Best effort: the server expires idle sessions itself.
        with contextlib.suppress(httpx.HTTPError):
            await self.client.request(
                "DELETE", self.url, headers=self._request_headers(), timeout=self.timeout
            )


def _from_body(body: bytes, content_type: str, request_id: int) -> dict[str, Any]:
    if content_type == "text/event-stream":
        for message in _sse_messages(body):
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
        raise MCPError("tool_server_protocol_error", "no response in the event stream")
    try:
        message = json.loads(body)
    except ValueError:
        raise MCPError("tool_server_protocol_error", "invalid JSON") from None
    if not isinstance(message, dict) or message.get("id") != request_id:
        raise MCPError("tool_server_protocol_error", "unexpected response")
    return message


def _sse_messages(body: bytes) -> list[Any]:
    messages: list[Any] = []
    for block in body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n\n"):
        data = [line[5:].lstrip() for line in block.split("\n") if line.startswith("data:")]
        if not data:
            continue
        try:
            messages.append(json.loads("\n".join(data)))
        except ValueError:
            continue
    return messages


def _remote_tool(item: Any) -> RemoteTool | None:
    if not isinstance(item, dict):
        return None
    name, schema = item.get("name"), item.get("inputSchema")
    if not isinstance(name, str) or not isinstance(schema, dict):
        return None
    raw = item.get("annotations")
    annotations: dict[str, Any] = raw if isinstance(raw, dict) else {}
    title = item.get("title") if isinstance(item.get("title"), str) else None
    return RemoteTool(
        name=name,
        description=str(item.get("description") or "")[:2000],
        input_schema=schema,
        read_only=annotations.get("readOnlyHint") is True,
        title=title,
    )


async def open_session(
    url: str, *, headers: Mapping[str, str], request_timeout: float, client: httpx.AsyncClient
) -> MCPSession:
    session = MCPSession(url, dict(headers), request_timeout, client)
    await session.initialize()
    return session
