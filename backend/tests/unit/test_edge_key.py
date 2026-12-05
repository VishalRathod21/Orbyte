"""NEXUS_EDGE_KEY: the API answers only the reverse proxy that holds the key (cloud demo)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from starlette.types import Receive, Scope, Send

from nexus.api.middleware import EdgeKeyMiddleware
from tests.conftest import build_settings
from tests.unit.test_api import make_client
from tests.unit.test_health import FakeCheck

KEY = "edge-" + "k" * 40  # a stand-in, not a credential
HEADER = "X-Nexus-Edge-Key"


def test_without_the_setting_nothing_is_checked() -> None:
    client, _ = make_client([FakeCheck("database")])
    with client:
        assert client.get("/readyz").status_code == 200
        assert client.get("/no-such-path").status_code == 404  # answered by the application


def test_a_request_without_the_key_is_refused_before_the_application() -> None:
    client, _ = make_client([FakeCheck("database")], edge_key=KEY)
    with client:
        for method, path in [("GET", "/readyz"), ("GET", "/v1/me"), ("POST", "/v1/auth/login"),
                             ("GET", "/metrics"), ("GET", "/.well-known/jwks.json"),
                             ("GET", "/no-such-path")]:  # fmt: skip
            resp = client.request(method, path)
            assert resp.status_code == 403, path
            assert resp.headers["content-type"] == "application/problem+json"
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json() == {
                "type": "about:blank",
                "title": "Forbidden",
                "status": 403,
                "detail": "This API is reachable only through its site.",
                "code": "edge_key_required",
            }
            # Still inside the request context: the refusal can be traced.
            assert resp.headers["x-request-id"]


@pytest.mark.parametrize(
    "presented", ["", "wrong", KEY[:-1], KEY + "x", KEY.upper(), f" {KEY}", f"Bearer {KEY}"]
)
def test_a_wrong_key_is_refused(presented: str) -> None:
    client, _ = make_client([FakeCheck("database")], edge_key=KEY)
    with client:
        assert client.get("/readyz", headers={HEADER: presented}).status_code == 403


def test_the_key_never_appears_in_a_refusal() -> None:
    client, _ = make_client([FakeCheck("database")], edge_key=KEY)
    with client:
        resp = client.get("/readyz", headers={HEADER: "wrong"})
    assert KEY not in resp.text
    assert KEY not in str(resp.headers)


def test_with_the_key_the_request_reaches_the_application() -> None:
    client, _ = make_client([FakeCheck("database")], edge_key=KEY)
    with client:
        assert client.get("/readyz", headers={HEADER: KEY}).status_code == 200
        # Answered by the application's router, not by the key check.
        assert client.get("/no-such-path", headers={HEADER: KEY}).status_code == 404


def test_liveness_needs_no_key() -> None:
    """The host's own probe has no key; /healthz says only that the process is up."""
    client, _ = make_client([FakeCheck("database")], edge_key=KEY)
    with client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "alive"


def test_a_short_key_is_refused_at_startup_without_echoing_it() -> None:
    with pytest.raises(ValidationError) as excinfo:
        build_settings(edge_key="too-short-key")
    assert "NEXUS_EDGE_KEY must be at least 32 bytes" in str(excinfo.value)
    assert "too-short-key" not in str(excinfo.value)


async def _client_seen(headers: dict[str, str], client: tuple[str, int]) -> Any:
    """The client address the application sees behind the middleware."""
    seen: dict[str, Any] = {}

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen["client"] = scope.get("client")

    async def receive() -> Any:  # pragma: no cover - never called
        return {"type": "http.request"}

    async def send(message: Any) -> None:
        seen.setdefault("status", message.get("status"))

    scope = {
        "type": "http",
        "path": "/v1/me",
        "client": client,
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    await EdgeKeyMiddleware(app, KEY)(scope, receive, send)
    return seen


async def test_the_key_holder_names_the_client_address() -> None:
    seen = await _client_seen({HEADER: KEY, "X-Nexus-Edge-Client": "203.0.113.7"}, ("10.0.0.9", 5))
    assert seen["client"] == ("203.0.113.7", 0)
    seen = await _client_seen({HEADER: KEY, "X-Nexus-Edge-Client": "2001:DB8::1"}, ("10.0.0.9", 5))
    assert seen["client"] == ("2001:db8::1", 0)


@pytest.mark.parametrize("named", ["", "not-an-address", "203.0.113.7, 10.0.0.1", "1.2.3.4:80"])
async def test_an_unusable_client_address_leaves_what_the_server_saw(named: str) -> None:
    seen = await _client_seen({HEADER: KEY, "X-Nexus-Edge-Client": named}, ("10.0.0.9", 5))
    assert seen["client"] == ("10.0.0.9", 5)


async def test_without_the_key_the_client_address_header_is_never_used() -> None:
    seen = await _client_seen({"X-Nexus-Edge-Client": "203.0.113.7"}, ("10.0.0.9", 5))
    assert "client" not in seen  # the application was not called
    assert seen["status"] == 403
