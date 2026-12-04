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


def test_a_client_that_disconnects_mid_request_is_not_a_server_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Milestone 6 regression: a cancelled upload raised starlette's ClientDisconnect from the
    body reader. It was logged as ``unhandled_exception`` and counted as a 500, which the 5xx
    alert watches. It is now a quiet 499."""
    from starlette.requests import ClientDisconnect

    client, _ = make_client([])
    app = cast(FastAPI, client.app)

    @app.post("/upload-cancelled")
    async def cancelled() -> None:
        raise ClientDisconnect()

    with client:
        resp = client.post("/upload-cancelled", content=b"partial")
        metrics = client.get("/metrics").text if any(
            getattr(r, "path", "") == "/metrics" for r in app.routes) else ""  # fmt: skip
    assert resp.status_code == 499
    assert resp.content == b""
    logged = capsys.readouterr().out
    assert "unhandled_exception" not in logged
    assert "client_disconnected" in logged
    # Counted with the client errors, never with the server errors the alert watches.
    for line in metrics.splitlines():
        if line.startswith("nexus_http_requests_total") and "upload-cancelled" in line:
            assert 'status="4xx"' in line, line


def _wrapped(driver_error: Exception, *, invalidated: bool = False) -> Exception:
    """The error as SQLAlchemy raises it for a connection in use: the asyncpg error translated
    by the dialect (``raise translated from driver_error``), then wrapped by class name."""
    import asyncpg
    from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
    from sqlalchemy.exc import DBAPIError

    dbapi = AsyncAdapt_asyncpg_dbapi(asyncpg)  # type: ignore[no-untyped-call]
    translate = dbapi._asyncpg_error_translate
    kind = next(translate[c] for c in type(driver_error).__mro__ if c in translate)
    translated = kind(f"{type(driver_error)}: {driver_error}")
    translated.__cause__ = driver_error
    wrapped = DBAPIError.instance(
        "SELECT 1", {}, translated, dbapi.Error, connection_invalidated=invalidated
    )
    assert isinstance(wrapped, Exception)
    return wrapped


def _raises(kind: str) -> Exception:
    import socket

    import asyncpg

    errors: dict[str, Exception] = {
        # Raised unwrapped: a connection could not be opened.
        "shutting-down": asyncpg.CannotConnectNowError("the database system is shutting down"),
        "admin-shutdown": asyncpg.AdminShutdownError("terminating connection"),
        "refused": ConnectionRefusedError("refused"),
        "reset": ConnectionResetError("reset"),
        "no-such-host": socket.gaierror(-3, "Temporary failure in name resolution"),
        # Raised wrapped by SQLAlchemy: a connection in use was lost.
        "sa-killed-mid-query": _wrapped(
            asyncpg.AdminShutdownError("terminating connection due to administrator command")
        ),
        "sa-connection-gone": _wrapped(
            asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
        ),
        "sa-connection-closed": _wrapped(
            asyncpg.InterfaceError("connection is closed"), invalidated=True
        ),
        # Faults, whatever their class: these must stay a 500.
        "sa-denied": _wrapped(asyncpg.InsufficientPrivilegeError("permission denied")),
        "sa-driver-misuse": _wrapped(
            asyncpg.InterfaceError("cannot perform operation: another operation is in progress")
        ),
        "sa-deadlock": _wrapped(asyncpg.DeadlockDetectedError("deadlock detected")),
        "sa-statement-timeout": _wrapped(asyncpg.QueryCanceledError("statement timeout")),
        "sa-bad-argument": _wrapped(asyncpg.DataError("invalid input for query argument $1")),
        "value": ValueError("a bug"),
    }
    return errors[kind]


@pytest.mark.parametrize(
    "kind",
    [
        "shutting-down",
        "admin-shutdown",
        "refused",
        "reset",
        "no-such-host",
        "sa-killed-mid-query",
        "sa-connection-gone",
        "sa-connection-closed",
    ],
)
def test_an_unreachable_database_is_a_503_with_retry_after(
    kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Milestone 6 regression: a request made while PostgreSQL restarted raised asyncpg's
    CannotConnectNowError (and, with the database stopped, socket.gaierror), answered 500 and
    was logged as ``unhandled_exception``."""
    client, _ = make_client([])
    app = cast(FastAPI, client.app)

    @app.get("/db")
    async def db() -> None:
        raise _raises(kind)

    with client:
        resp = client.get("/db")
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["code"] == "service_unavailable"
    assert "shutting down" not in resp.text  # no internals
    assert "SELECT" not in resp.text
    assert "connection" not in resp.text
    assert set(resp.json()) == {"type", "title", "status", "detail", "code"}
    logged = capsys.readouterr().out
    assert "dependency_unavailable" in logged
    assert "unhandled_exception" not in logged


@pytest.mark.parametrize(
    "kind",
    [
        "sa-denied",
        "sa-driver-misuse",
        "sa-deadlock",
        "sa-statement-timeout",
        "sa-bad-argument",
        "value",
    ],
)
def test_other_failures_are_still_a_logged_500(
    kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A denied statement, a deadlock, a timeout or a bug is not "temporarily unavailable": it
    stays a 500. Milestone 6 closure: SQLAlchemy's InterfaceError was answered 503 by class,
    which also covers the driver being used wrongly."""
    client, _ = make_client([])
    app = cast(FastAPI, client.app)

    @app.get("/broken")
    async def broken() -> None:
        raise _raises(kind)

    with client:
        resp = client.get("/broken")
    assert resp.status_code == 500
    assert "retry-after" not in resp.headers
    assert resp.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "detail": "An unexpected error occurred",
    }
    logged = capsys.readouterr().out
    assert "unhandled_exception" in logged
    assert "dependency_unavailable" not in logged


def test_docs_disabled_in_production() -> None:
    client, _ = make_client([], env="production", log_format="json")
    with client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_docs_enabled_locally(healthy_client: TestClient) -> None:
    assert healthy_client.get("/openapi.json").status_code == 200
