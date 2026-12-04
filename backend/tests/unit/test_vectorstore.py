"""Qdrant client factory, readiness check and import boundary (P0a; ADR-0022): U2, U3, U4, U6."""

from __future__ import annotations

import ast
import asyncio
import warnings
from pathlib import Path
from typing import Any

import pytest
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.http.models import CollectionsResponse

from nexus.core.container import Container
from nexus.core.health import run_checks
from nexus.core.vectorstore import QdrantCheck, create_qdrant_client
from tests.conftest import build_settings

KEY = "qdrant-test-key-" + "y" * 16
SRC = Path(__file__).resolve().parents[2] / "src" / "nexus"


def qdrant(**overrides: Any) -> dict[str, Any]:
    return {
        "qdrant_url": "http://qdrant:6333",
        "qdrant_api_key": KEY,
        "qdrant_access": "read_only",
        **overrides,
    }


class FakeClient:
    def __init__(self, error: Exception | None = None, delay: float = 0) -> None:
        self.error, self.delay, self.calls = error, delay, 0

    async def get_collections(self) -> CollectionsResponse:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return CollectionsResponse(collections=[])


def _unauthorized() -> UnexpectedResponse:
    # What the client raises on 401/403; its message includes the raw response body.
    return UnexpectedResponse(
        status_code=401,
        reason_phrase="Unauthorized",
        content=f"Invalid api-key {KEY}".encode(),
        headers=None,  # type: ignore[arg-type]
    )


# ------------------------------------------------------------------------------------- U4


async def test_check_healthy_when_listing_succeeds() -> None:
    client = FakeClient()
    report = await run_checks([QdrantCheck(client)], timeout_seconds=1)
    assert report.ready
    assert client.calls == 1
    assert report.checks[0].name == "qdrant"


@pytest.mark.parametrize(
    "error",
    [_unauthorized(), ConnectionRefusedError(f"refused http://k:{KEY}@qdrant")],
    ids=["unauthorized", "connection-refused"],
)
async def test_check_unhealthy_reports_only_the_exception_type(error: Exception) -> None:
    report = await run_checks([QdrantCheck(FakeClient(error=error))], timeout_seconds=1)
    assert not report.ready
    assert report.checks[0].error == type(error).__name__
    assert KEY not in str(report)


async def test_check_times_out() -> None:
    report = await run_checks([QdrantCheck(FakeClient(delay=5))], timeout_seconds=0.1)
    assert not report.ready
    assert "timed out" in (report.checks[0].error or "")


# ------------------------------------------------------------------------------------- factory


async def test_factory_uses_rest_with_this_process_key_and_no_startup_probe() -> None:
    client = create_qdrant_client(build_settings(**qdrant()))  # no server: construction is offline
    try:
        options = client.init_options
        assert options["url"] == "http://qdrant:6333"
        assert options["api_key"] == KEY
        assert options["prefer_grpc"] is False
        assert options["timeout"] == 5
        assert options["check_compatibility"] is False
    finally:
        await client.close()


def test_factory_requires_configuration() -> None:
    with pytest.raises(ValueError, match="not configured"):
        create_qdrant_client(build_settings())


async def test_insecure_key_warning_silenced_only_outside_deployed_envs() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        client = create_qdrant_client(build_settings(**qdrant()))
        await client.close()
    assert not [w for w in caught if "insecure connection" in str(w.message)]


async def test_deployed_https_client_constructs_without_warnings() -> None:
    settings = build_settings(
        env="production", log_format="json", **qdrant(qdrant_url="https://qdrant:6333")
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        client = create_qdrant_client(settings)
        await client.close()
    assert not [w for w in caught if "insecure" in str(w.message)]


# ------------------------------------------------------------------------------------- U3


async def test_container_registers_qdrant_check_only_when_configured() -> None:
    plain = await Container.create(build_settings())
    try:
        assert [c.name for c in plain.health_checks] == ["database", "redis", "broker"]
    finally:
        await plain.aclose()

    with_qdrant = await Container.create(build_settings(**qdrant()))
    try:
        assert [c.name for c in with_qdrant.health_checks] == [
            "database",
            "redis",
            "broker",
            "qdrant",
        ]
        assert KEY not in repr(with_qdrant)
    finally:
        await with_qdrant.aclose()


# ------------------------------------------------------------------------------------- U6


def _imports_qdrant(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name.split(".")[0] == "qdrant_client" for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == (
            "qdrant_client"
        ):
            return True
    return False


def test_only_vectorstore_imports_qdrant_client() -> None:
    importers = sorted(
        p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py") if _imports_qdrant(p)
    )
    assert importers == ["core/vectorstore.py"]
