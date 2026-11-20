from __future__ import annotations

from collections.abc import Iterator

import pytest
from celery import Celery

from nexus.core.async_runner import runner
from nexus.worker import WORK_QUEUES, build_dead_letter_queues, create_celery_app
from tests.conftest import build_settings


@pytest.fixture
def app() -> Iterator[Celery]:
    app = create_celery_app(build_settings())
    app.loader.import_default_modules()
    yield app
    runner.close()


def test_reliability_settings(app: Celery) -> None:
    conf = app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.accept_content == ["json"]
    assert conf.task_serializer == "json"
    assert conf.task_create_missing_queues is False


def test_work_queues_have_dead_letter_routing(app: Celery) -> None:
    queues = {q.name: q for q in app.conf.task_queues}
    assert set(queues) == set(WORK_QUEUES)
    for name, q in queues.items():
        assert q.durable
        assert q.queue_arguments == {
            "x-dead-letter-exchange": "nexus.dlx",
            "x-dead-letter-routing-key": name,
        }


def test_dead_letter_queues_are_not_consumed(app: Celery) -> None:
    consumed = {q.name for q in app.conf.task_queues}
    dlqs = {q.name for q in build_dead_letter_queues()}
    assert dlqs == {f"dlq.{n}" for n in WORK_QUEUES}
    assert not consumed & dlqs


def test_system_tasks_registered(app: Celery) -> None:
    assert "nexus.system.ping" in app.tasks
    assert "nexus.system.dependency_check" in app.tasks


def test_ping_task_runs_through_async_runner(app: Celery) -> None:
    result = app.tasks["nexus.system.ping"].apply(kwargs={"echo": "hi"}).get()
    assert result["pong"] is True
    assert result["echo"] == "hi"


def test_async_task_reuses_loop_between_invocations(app: Celery) -> None:
    ping = app.tasks["nexus.system.ping"]
    ping.apply().get()
    loop_after_first = runner.loop
    ping.apply().get()
    assert runner.loop is loop_after_first
    assert not loop_after_first.is_closed()


def test_task_routed_to_default_queue(app: Celery) -> None:
    route = app.amqp.router.route({}, "nexus.system.ping")
    assert route["queue"].name == "default"
