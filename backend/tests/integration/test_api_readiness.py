"""Readiness probe against real dependencies using the real Container."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from nexus.main import create_app
from tests.integration.conftest import PostgresInfo, S3Info, s3_settings


def _settings(pg: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str, **kw: Any) -> Any:
    values: dict[str, Any] = {
        "database_url": pg.app_url,
        "redis_url": f"{redis_url}/0",
        "celery_broker_url": rabbitmq_url,
        "celery_result_backend": f"{redis_url}/1",
    }
    return s3_settings(s3, **{**values, **kw})


def test_readyz_ready_with_real_dependencies(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> None:
    app = create_app(_settings(migrated_postgres, s3, redis_url, rabbitmq_url))
    with TestClient(app) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ready"
        assert set(body["checks"]) == {"database", "redis", "broker"}
        assert client.get("/healthz").status_code == 200


def test_readyz_not_ready_when_database_unreachable(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> None:
    settings = _settings(
        migrated_postgres,
        s3,
        redis_url,
        rabbitmq_url,
        database_url="postgresql+asyncpg://nexus_app:wrong@127.0.0.1:1/nexus",
        readiness_timeout_seconds=2,
    )
    with TestClient(create_app(settings)) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 503
        checks = resp.json()["checks"]
        assert checks["database"]["healthy"] is False
        assert checks["redis"]["healthy"] is True
        assert checks["broker"]["healthy"] is True
        # liveness is unaffected by dependency failures
        assert client.get("/healthz").status_code == 200


def test_app_role_credentials_used_at_runtime(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> None:
    """The runtime container must connect as nexus_app (never as the owner)."""
    import uuid

    from sqlalchemy import text

    from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext

    app = create_app(_settings(migrated_postgres, s3, redis_url, rabbitmq_url))
    with TestClient(app) as client:
        container = client.app.state.container  # type: ignore[attr-defined]

        async def whoami() -> str:
            # Application access goes through the tenancy gateway (raw engine use is blocked).
            ctx = TenantContext(
                tenant_id=uuid.uuid4(),
                actor_type=ActorType.SYSTEM,
                purpose=SystemPurpose.AUTH_REFRESH,
            )
            async with container.db.scoped(ctx) as session:
                return str((await session.execute(text("SELECT current_user"))).scalar())

        assert client.portal.call(whoami) == "nexus_app"  # type: ignore[union-attr]
