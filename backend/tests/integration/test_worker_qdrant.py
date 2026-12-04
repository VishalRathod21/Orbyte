"""The worker's existing dependency_check with Qdrant configured: admin key (P0a; I5, CI4).

Same in-process ``solo`` worker as tests/integration/test_worker.py, with its own Celery app built
from worker settings (admin Qdrant key). RabbitMQ semantics are untouched.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker

from nexus.core.async_runner import runner
from nexus.worker import create_celery_app, declare_dead_letter_topology
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    qdrant_settings,
    s3_settings,
)


@pytest.fixture(scope="module")
def qdrant_worker_app(
    rabbitmq_url: str,
    redis_url: str,
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
) -> Iterator[Celery]:
    runner.close()  # a fresh loop, so the worker container is built from these settings
    settings = s3_settings(
        s3,
        database_url=migrated_postgres.app_url,
        redis_url=f"{redis_url}/0",
        celery_broker_url=rabbitmq_url,
        celery_result_backend=f"{redis_url}/1",
        readiness_timeout_seconds=10,
        **qdrant_settings(qdrant, "admin"),
    )
    app = create_celery_app(settings)
    app.loader.import_default_modules()
    import celery.contrib.testing.tasks  # noqa: F401  (registers celery.ping for start_worker)

    declare_dead_letter_topology(app)
    try:
        with start_worker(app, pool="solo", perform_ping_check=True, shutdown_timeout=30):
            yield app
    finally:
        runner.close()


def test_dependency_check_includes_qdrant_with_admin_key(qdrant_worker_app: Celery) -> None:
    report = qdrant_worker_app.tasks["nexus.system.dependency_check"].delay().get(timeout=60)
    assert report["ready"] is True, report
    assert set(report["checks"]) == {"database", "redis", "broker", "qdrant"}
    assert report["checks"]["qdrant"] == {"healthy": True, "error": None}
