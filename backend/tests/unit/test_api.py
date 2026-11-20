from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus.core.config import Settings
from nexus.core.container import Container
from nexus.main import create_app
from tests.conftest import build_settings
from tests.unit.test_health import FakeCheck


@dataclass
class FakeContainer:
    settings: Settings
    health_checks: list[Any] = field(default_factory=list)
    closed: bool = False

    async def aclose(self) -> None:
        self.closed = True


def make_client(checks: list[Any], **settings_overrides: Any) -> tuple[TestClient, FakeContainer]:
    settings = build_settings(**settings_overrides)
    fake = FakeContainer(settings=settings, health_checks=checks)

    async def factory(_: Settings) -> Container:
        return cast(Container, fake)

    app = create_app(settings, container_factory=factory)
    return TestClient(app, raise_server_exceptions=False), fake


@pytest.fixture
def healthy_client() -> Iterator[TestClient]:
    client, _ = make_client([FakeCheck("database"), FakeCheck("redis"), FakeCheck("broker")])
    with client:
        yield client


def test_healthz_is_alive_without_dependencies() -> None:
    client, _ = make_client([FakeCheck("database", error=ConnectionError("down"))])
    with client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "alive"


def test_readyz_ok(healthy_client: TestClient) -> None:
    resp = healthy_client.get("/readyz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert set(body["checks"]) == {"database", "redis", "broker"}
    assert all(c["healthy"] for c in body["checks"].values())


def test_readyz_503_when_dependency_down() -> None:
    client, _ = make_client([FakeCheck("database"), FakeCheck("redis", error=OSError("refused"))])
    with client:
        resp = client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["redis"] == {
        "healthy": False,
        "latency_ms": pytest.approx(0, abs=50),
        "error": "OSError",
    }
    assert body["checks"]["database"]["healthy"] is True


def test_lifespan_closes_container() -> None:
    client, fake = make_client([])
    with client:
        assert not fake.closed
    assert fake.closed


def test_request_id_generated_and_propagated(healthy_client: TestClient) -> None:
    generated = healthy_client.get("/healthz").headers["x-request-id"]
    assert len(generated) == 32
    echoed = healthy_client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert echoed.headers["x-request-id"] == "abc-123"


def test_malformed_request_id_is_replaced(healthy_client: TestClient) -> None:
    resp = healthy_client.get("/healthz", headers={"X-Request-ID": "bad id\twith spaces"})
    assert resp.headers["x-request-id"] != "bad id\twith spaces"


def test_unknown_route_returns_problem_json(healthy_client: TestClient) -> None:
    resp = healthy_client.get("/v1/does-not-exist")
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["status"] == 404


def test_unhandled_exception_returns_generic_500() -> None:
    client, _ = make_client([])
    app = cast(FastAPI, client.app)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    with client:
        resp = client.get("/boom")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert "secret internal detail" not in resp.text


def test_docs_disabled_in_production() -> None:
    client, _ = make_client([], env="production", log_format="json")
    with client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_docs_enabled_locally(healthy_client: TestClient) -> None:
    assert healthy_client.get("/openapi.json").status_code == 200
