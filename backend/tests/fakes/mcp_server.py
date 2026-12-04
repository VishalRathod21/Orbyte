"""An in-memory MCP server for tests, reached through ``httpx.MockTransport`` (no network).

Speaks the Streamable HTTP transport's JSON-RPC: ``initialize`` (returns a session id),
``notifications/initialized``, ``tools/list`` (optionally paginated) and ``tools/call``; answers
as JSON or, with ``sse=True``, as a one-event ``text/event-stream``. Every request is recorded.

Milestone 2.2: ``executions`` lists the side effects a ``tools/call`` really performed (a replay of
an idempotent call is not one). With ``idempotent=True`` the server deduplicates calls by the
idempotency key in ``params._meta`` and answers a repeated key with the first call's result.
``in_flight`` (called after the side effect, before the answer) can raise to make the call's
answer never arrive: an exception of the caller's own (a crashed worker) or an httpx transport
error (a dropped connection).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from nexus.modules.tools.mcp_client import IDEMPOTENCY_META_KEY

SEARCH_TOOL = {
    "name": "search",
    "title": "Wiki search",
    "description": "Search the company wiki. Returns matching page extracts.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "maxLength": 200, "description": "words to look for"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5},
        },
        "required": ["query"],
    },
    "annotations": {"readOnlyHint": True},
}
DELETE_TOOL = {
    "name": "delete_page",
    "description": "Delete a wiki page.",
    "inputSchema": {"type": "object", "properties": {"page": {"type": "string"}},
                    "required": ["page"]},
    "annotations": {"readOnlyHint": False, "destructiveHint": True},
}  # fmt: skip
FANCY_TOOL = {
    "name": "fancy",
    "description": "Uses schema features Nexus refuses.",
    "inputSchema": {"type": "object", "properties": {"q": {"anyOf": [{"type": "string"}]}}},
    "annotations": {"readOnlyHint": True},
}


@dataclass
class FakeMCPServer:
    tools: list[dict[str, Any]] = field(
        default_factory=lambda: [SEARCH_TOOL, DELETE_TOOL, FANCY_TOOL]
    )
    sse: bool = False
    token: str | None = None
    page_size: int | None = None
    # tool name -> function(arguments) -> (text, is_error)
    handlers: dict[str, Callable[[dict[str, Any]], tuple[str, bool]]] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)
    status_override: int | None = None
    session_id: str = "sess-1"
    call_status_override: int | None = None  # only for tools/call (initialize still works)
    idempotent: bool = False
    executions: list[dict[str, Any]] = field(default_factory=list)
    replays: list[str] = field(default_factory=list)
    in_flight: Callable[[str], None] | None = None  # tool name -> may raise
    _by_key: dict[str, tuple[str, bool]] = field(default_factory=dict)

    @property
    def calls(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r.get("method") == "tools/call"]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912 - per method
        if request.method == "DELETE":
            return httpx.Response(204)
        if self.status_override is not None:
            return httpx.Response(self.status_override)
        if (
            self.token is not None
            and request.headers.get("authorization") != f"Bearer {self.token}"
        ):
            return httpx.Response(401)
        message = json.loads(request.content)
        self.requests.append({**message, "_headers": dict(request.headers)})
        method = message.get("method")
        if "id" not in message:  # a notification
            return httpx.Response(202)
        if method != "initialize" and request.headers.get("mcp-session-id") != self.session_id:
            return httpx.Response(400)
        if method == "initialize":
            result: Any = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-wiki", "version": "1"},
            }
        elif method == "tools/list":
            result = self._list(message.get("params") or {})
        elif method == "tools/call":
            if self.call_status_override is not None:
                return httpx.Response(self.call_status_override)
            params = message["params"]
            key = (params.get("_meta") or {}).get(IDEMPOTENCY_META_KEY)
            if self.idempotent and key is not None and key in self._by_key:
                self.replays.append(key)
                text, is_error = self._by_key[key]
            else:
                handler = self.handlers.get(params["name"])
                if handler is None:
                    text, is_error = f"results for {json.dumps(params['arguments'])}", False
                else:
                    text, is_error = handler(params["arguments"])
                self.executions.append({"tool": params["name"], "key": key})
                if self.idempotent and key is not None:
                    self._by_key[key] = (text, is_error)
            if self.in_flight is not None:
                self.in_flight(params["name"])  # may raise: the answer never arrives
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        else:
            return self._reply(message["id"], error={"code": -32601, "message": "no such method"})
        headers = {"Mcp-Session-Id": self.session_id} if method == "initialize" else {}
        return self._reply(message["id"], result=result, headers=headers)

    def _list(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.page_size is None:
            return {"tools": self.tools}
        start = int(params.get("cursor") or 0)
        page = self.tools[start : start + self.page_size]
        more = start + self.page_size < len(self.tools)
        return {"tools": page, **({"nextCursor": str(start + self.page_size)} if more else {})}

    def _reply(
        self, request_id: Any, *, result: Any = None, error: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:  # fmt: skip
        body = {"jsonrpc": "2.0", "id": request_id}
        body.update({"error": error} if error is not None else {"result": result})
        if self.sse:
            text = f"event: message\ndata: {json.dumps(body)}\n\n"
            return httpx.Response(
                200, text=text, headers={"Content-Type": "text/event-stream", **(headers or {})}
            )
        return httpx.Response(200, json=body, headers=headers or {})
