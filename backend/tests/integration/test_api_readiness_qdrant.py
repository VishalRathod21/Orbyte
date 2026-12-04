"""/readyz with Qdrant configured: authenticated with the read-only key (P0a; I5, CI3)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from nexus.main import create_app
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    qdrant_settings,
    s3_settings,
)


def _settings(pg: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str, **kw: Any) -> Any:
    values: dict[str, Any] = {
        "database_url": pg.app_url,
        "redis_url": f"{redis_url}/0",
        "celery_broker_url": rabbitmq_url,
        "celery_result_backend": f"{redis_url}/1",
        "readiness_timeout_seconds": 10,
    }
    return s3_settings(s3, **{**values, **kw})


def test_readyz_includes_qdrant_with_read_only_key(
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    redis_url: str,
    rabbitmq_url: str,
    qdrant: QdrantServer,
) -> None:
    settings = _settings(
        migrated_postgres, s3, redis_url, rabbitmq_url, **qdrant_settings(qdrant, "read_only")
    )
    with TestClient(create_app(settings)) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ready"
        assert set(body["checks"]) == {"database", "redis", "broker", "qdrant"}
        assert body["checks"]["qdrant"]["healthy"] is True
        assert qdrant.read_only_key not in resp.text


def test_readyz_not_ready_with_a_wrong_qdrant_key(
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    redis_url: str,
    rabbitmq_url: str,
    qdrant: QdrantServer,
) -> None:
    wrong = "wrong-qdrant-key-0123456789abcdef"
    settings = _settings(
        migrated_postgres,
        s3,
        redis_url,
        rabbitmq_url,
        **qdrant_settings(qdrant, "read_only", qdrant_api_key=wrong),
    )
    with TestClient(create_app(settings)) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 503
        checks = resp.json()["checks"]
        assert checks["qdrant"] == {
            "healthy": False,
            "latency_ms": checks["qdrant"]["latency_ms"],
            "error": "UnexpectedResponse",
        }
        assert all(checks[name]["healthy"] for name in ("database", "redis", "broker"))
        assert wrong not in resp.text
        assert client.get("/healthz").status_code == 200  # liveness unaffected
