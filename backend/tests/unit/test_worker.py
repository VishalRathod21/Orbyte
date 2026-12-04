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


# ------------------------------------------------------------ Milestone 2: approval-resume queue


def test_queue_names_are_only_ever_appended() -> None:
    """RabbitMQ refuses a redeclaration with other arguments; existing names keep their place."""
    assert WORK_QUEUES[:5] == ("default", "ingest", "agents", "evals", "ingest_bulk")
    assert WORK_QUEUES[5:] == ("agents_priority", "retention")


@pytest.mark.parametrize(
    ("task", "queue"),
    [
        ("nexus.tenant.agents.resume", "agents_priority"),
        ("nexus.tenant.agents.run", "agents"),
        ("nexus.tenant.evals.run", "agents"),
        ("nexus.tenant.evals.batch", "agents"),  # Milestone 2 B: stays behind queued runs
        ("nexus.tenant.documents.ingest", "ingest"),
        ("nexus.tenant.something_else", "default"),
    ],
)
def test_only_approval_resumes_are_prioritized(app: Celery, task: str, queue: str) -> None:
    assert app.amqp.router.route({}, task)["queue"].name == queue


def test_no_worker_depends_on_rabbitmqs_deprecated_global_qos(app: Celery) -> None:
    """Milestone 2.1: resumes have their own worker pool; the shared-window step is gone."""
    from nexus.tasks.consumer import SharedPrefetch

    assert SharedPrefetch not in app.steps["consumer"]
    assert app.conf.worker_prefetch_multiplier == 1


def test_each_agent_worker_pool_consumes_one_queue() -> None:
    from nexus.cli import AGENT_RESUME_WORKER_ARGS, AGENT_WORKER_ARGS

    assert "--queues=agents" in AGENT_WORKER_ARGS
    assert "--queues=agents_priority" in AGENT_RESUME_WORKER_ARGS
    assert AGENT_WORKER_ARGS - {"--queues=agents"} == AGENT_RESUME_WORKER_ARGS - {
        "--queues=agents_priority"
    }  # same runtime: threads pool, one task at a time


def test_evaluation_batches_are_leased_and_never_enqueued_by_a_principal(app: Celery) -> None:
    from nexus.tasks.evaluations import EVAL_BATCH_TASK, EVAL_TASK
    from nexus.tasks.tenancy import tenant_task_spec

    batch, first = tenant_task_spec(EVAL_BATCH_TASK), tenant_task_spec(EVAL_TASK)
    assert batch is not None
    assert first is not None
    assert batch.enqueue_permission is None  # only the evaluation chain publishes it
    assert batch.leased
    assert first.leased
    assert batch.lock_ttl_seconds == 1800  # a batch is bounded to ~20 minutes
    assert first.lock_ttl_seconds == 7200  # unchanged: upgrade-safe for old in-flight runs
    assert EVAL_BATCH_TASK in app.tasks
