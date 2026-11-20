"""Celery end-to-end against real RabbitMQ (broker) and Redis (result backend).

The worker runs in-process (``solo`` pool, in a thread) so tasks execute through the real
AsyncRunner exactly as in production, minus the prefork process model.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from celery.exceptions import Reject
from kombu import Connection, Queue

from nexus.core.async_runner import runner
from nexus.worker import (
    DEAD_LETTER_EXCHANGE,
    WORK_QUEUES,
    create_celery_app,
    declare_dead_letter_topology,
)
from tests.integration.conftest import PostgresInfo, S3Info, s3_settings


@pytest.fixture(scope="module")
def celery_app(
    rabbitmq_url: str, redis_url: str, migrated_postgres: PostgresInfo, s3: S3Info
) -> Iterator[Celery]:
    settings = s3_settings(
        s3,
        database_url=migrated_postgres.app_url,
        redis_url=f"{redis_url}/0",
        celery_broker_url=rabbitmq_url,
        celery_result_backend=f"{redis_url}/1",
    )
    app = create_celery_app(settings)
    app.loader.import_default_modules()
    import celery.contrib.testing.tasks  # noqa: F401  (registers celery.ping for start_worker)

    @app.task(name="tests.reject_without_requeue")
    def reject_task() -> None:
        raise Reject("poison message", requeue=False)

    declare_dead_letter_topology(app)
    try:
        with start_worker(app, pool="solo", perform_ping_check=True, shutdown_timeout=30):
            yield app
    finally:
        runner.close()


def test_ping_roundtrip(celery_app: Celery) -> None:
    result = celery_app.tasks["nexus.system.ping"].delay(echo="hello")
    payload = result.get(timeout=30)
    assert payload["pong"] is True
    assert payload["echo"] == "hello"
    assert result.status == "SUCCESS"


def test_many_pings_reuse_the_worker_event_loop(celery_app: Celery) -> None:
    results = [celery_app.tasks["nexus.system.ping"].delay(echo=str(i)) for i in range(10)]
    assert [r.get(timeout=30)["echo"] for r in results] == [str(i) for i in range(10)]


def test_dependency_check_from_worker(celery_app: Celery) -> None:
    """Exercises the worker container (DB, Redis, broker) on the worker's own event loop, twice,
    proving loop-bound pools are reused across tasks rather than broken by a new loop."""
    task = celery_app.tasks["nexus.system.dependency_check"]
    first = task.delay().get(timeout=60)
    second = task.delay().get(timeout=60)
    for report in (first, second):
        assert report["ready"] is True, report
        assert set(report["checks"]) == {"database", "redis", "broker"}


def test_work_and_dead_letter_queues_exist(celery_app: Celery) -> None:
    with Connection(celery_app.conf.broker_url) as conn:
        channel = conn.default_channel
        for name in WORK_QUEUES:
            # passive declare raises if the queue doesn't exist
            Queue(name, channel=channel).queue_declare(passive=True)
            Queue(f"dlq.{name}", channel=channel).queue_declare(passive=True)
        DEAD_LETTER_EXCHANGE(channel).declare(passive=True)


def test_rejected_message_is_dead_lettered(celery_app: Celery) -> None:
    with Connection(celery_app.conf.broker_url) as conn:
        dlq = Queue("dlq.default", channel=conn.default_channel)
        dlq.purge()
        celery_app.send_task("tests.reject_without_requeue", queue="default")
        message: Any = None
        deadline = time.monotonic() + 15
        while message is None and time.monotonic() < deadline:
            message = dlq.get(no_ack=True)
            if message is None:
                time.sleep(0.2)
        assert message is not None, "rejected message did not reach dlq.default"
        assert message.headers["task"] == "tests.reject_without_requeue"
