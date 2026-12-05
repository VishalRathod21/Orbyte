"""Pure-ASGI request context middleware (no BaseHTTPMiddleware: keeps streaming/SSE intact)."""

from __future__ import annotations

import hmac
import ipaddress
import json
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nexus.core.logging import bind_context, clear_context, get_logger
from nexus.core.metrics import HTTP_DURATION, HTTP_REQUESTS
from nexus.core.tracing import TRACE_HEADER, new_trace_id, trace_id_from, traceparent

REQUEST_ID_HEADER = "x-request-id"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_QUIET_PATHS = frozenset({"/healthz", "/readyz"})
log = get_logger("nexus.access")


class RequestContextMiddleware:
    """Assigns/propagates X-Request-ID, binds it to the logging context, logs one access line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = dict(scope["headers"])
        incoming = raw_headers.get(REQUEST_ID_HEADER.encode(), b"").decode("latin-1")
        # Accept a client-supplied id only if it's well-formed (prevents log injection).
        request_id = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        # Phase 4 (ADR-0043): W3C trace id, the caller's when valid, else new.
        trace_id = (
            trace_id_from(raw_headers.get(TRACE_HEADER.encode(), b"").decode("latin-1"))
            or new_trace_id()
        )
        status_code = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                headers.append((REQUEST_ID_HEADER.encode(), request_id.encode()))
                headers.append((TRACE_HEADER.encode(), traceparent(trace_id).encode()))
                message["headers"] = headers
            await send(message)

        clear_context()
        bind_context(request_id=request_id, trace_id=trace_id)
        scope.setdefault("state", {})["request_id"] = request_id  # request.state.request_id
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            path = scope.get("path", "")
            elapsed = time.perf_counter() - start
            # Route *template* ("/v1/documents/{document_id}"), never the raw path: ids stay out of
            # metric labels. Unmatched paths share one label.
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = str(scope.get("method", ""))
            HTTP_REQUESTS.inc(method=method, route=route, status=f"{status_code // 100}xx")
            HTTP_DURATION.observe(elapsed, method=method, route=route)
            if path not in _QUIET_PATHS or status_code >= 400:
                log.info(
                    "http_request",
                    method=scope.get("method"),
                    path=path,
                    status=status_code,
                    duration_ms=round((time.perf_counter() - start) * 1000, 2),
                )
            clear_context()


EDGE_KEY_HEADER = "x-nexus-edge-key"
EDGE_CLIENT_HEADER = "x-nexus-edge-client"
_EDGE_EXEMPT_PATHS = frozenset({"/healthz"})  # liveness for the host's own probe; says nothing


class EdgeKeyMiddleware:
    """Refuses every request that does not carry the configured edge key (NEXUS_EDGE_KEY).

    For deployments where a reverse proxy on another host is the only intended caller, and
    the API's own host puts further proxies in between. The holder of the key also names the
    client address (X-Nexus-Edge-Client): sign-in limits and audit records then use the
    visitor's address whatever those other proxies do to X-Forwarded-For. Nobody without the
    key can supply either.
    """

    def __init__(self, app: ASGIApp, key: str) -> None:
        self.app = app
        self._key = key.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in _EDGE_EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        if hmac.compare_digest(headers.get(EDGE_KEY_HEADER.encode(), b""), self._key):
            named = headers.get(EDGE_CLIENT_HEADER.encode(), b"").decode("latin-1")
            try:
                address = str(ipaddress.ip_address(named)) if named else None
            except ValueError:
                address = None  # not an address: keep what the server saw
            if address is not None:
                scope["client"] = (address, 0)
            await self.app(scope, receive, send)
            return
        body = json.dumps(
            {
                "type": "about:blank",
                "title": "Forbidden",
                "status": 403,
                "detail": "This API is reachable only through its site.",
                "code": "edge_key_required",
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/problem+json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
