"""Celery application (RabbitMQ broker, Redis result backend).

Entrypoints: ``nexus worker`` / ``nexus beat`` (or ``celery -A nexus.worker ...``).

Delivery semantics: tasks are acknowledged *after* execution (``acks_late``) and re-queued if the
worker process dies (``task_reject_on_worker_lost``), so tasks must be idempotent. Every work queue
has a dead-letter exchange: messages rejected with ``requeue=False`` land in ``dlq.<queue>`` for
inspection instead of being lost or retried forever.
"""

from __future__ import annotations

from typing import Any

from celery import Celery, current_app, signals
from kombu import Connection, Exchange, Queue

from nexus.core.async_runner import runner
from nexus.core.config import Settings, get_settings
from nexus.core.logging import configure_logging, get_logger

WORK_EXCHANGE = Exchange("nexus", type="direct", durable=True)
DEAD_LETTER_EXCHANGE = Exchange("nexus.dlx", type="direct", durable=True)
# Queue names are fixed now: RabbitMQ refuses to redeclare a queue with different arguments.
WORK_QUEUES = ("default", "ingest", "agents", "evals")

log = get_logger(__name__)


def build_work_queues() -> list[Queue]:
    return [
        Queue(
            name,
            exchange=WORK_EXCHANGE,
            routing_key=name,
            durable=True,
            queue_arguments={
                "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE.name,
                "x-dead-letter-routing-key": name,
            },
        )
        for name in WORK_QUEUES
    ]


def build_dead_letter_queues() -> list[Queue]:
    # Never consumed by workers (that would re-execute poison messages); inspected by operators.
    return [
        Queue(f"dlq.{name}", exchange=DEAD_LETTER_EXCHANGE, routing_key=name, durable=True)
        for name in WORK_QUEUES
    ]


def declare_dead_letter_topology(app: Celery) -> None:
    with app.connection_for_write() as conn:
        _declare(conn)


def _declare(conn: Connection) -> None:
    channel = conn.default_channel
    DEAD_LETTER_EXCHANGE(channel).declare()
    for queue in build_dead_letter_queues():
        queue(channel).declare()


def create_celery_app(settings: Settings) -> Celery:
    app = Celery("nexus")
    # Tasks resolve their dependencies from the app executing them (see tasks.base), so a test app
    # built with test settings never falls back to the process environment.
    app.nexus_settings = settings
    app.conf.update(
        broker_url=settings.celery_broker_url.get_secret_value(),
        result_backend=settings.celery_result_backend.get_secret_value(),
        # serialization: JSON only (never pickle untrusted payloads)
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        # reliability
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        worker_cancel_long_running_tasks_on_connection_loss=True,
        broker_connection_retry_on_startup=True,
        broker_transport_options={"confirm_publish": True},
        task_track_started=True,
        result_expires=settings.celery_result_expires_seconds,
        # routing
        task_queues=build_work_queues(),
        task_default_queue="default",
        task_default_exchange=WORK_EXCHANGE.name,
        task_default_exchange_type="direct",
        task_default_routing_key="default",
        task_create_missing_queues=False,
        # Routing lives in one place (per-task `queue=` is deprecated in Celery 5.7).
        # Later milestones add e.g. "nexus.knowledge.*" -> ingest, "nexus.agents.*" -> agents.
        task_routes={"nexus.system.*": {"queue": "default"}},
        # logging is configured by us (see setup_logging handler)
        worker_hijack_root_logger=False,
        imports=("nexus.tasks.system",),
    )
    return app


# ---------------------------------------------------------------- signal handlers


def _app_settings() -> Settings:
    settings: Settings | None = getattr(current_app, "nexus_settings", None)
    return settings or get_settings()


@signals.setup_logging.connect
def _setup_logging(**_: Any) -> None:
    # Connecting to this signal stops Celery from installing its own logging configuration.
    settings = _app_settings()
    configure_logging(settings.log_level, settings.log_format)


@signals.worker_init.connect
def _on_worker_init(sender: Any = None, **_: Any) -> None:
    app = getattr(sender, "app", None)
    if app is not None:
        declare_dead_letter_topology(app)
        log.info("dead_letter_topology_declared", queues=[f"dlq.{q}" for q in WORK_QUEUES])


@signals.worker_process_shutdown.connect
def _on_child_shutdown(**_: Any) -> None:
    # prefork child exiting: dispose loop-bound resources (DB pools, redis, S3 clients).
    runner.close()


@signals.worker_shutdown.connect
def _on_worker_shutdown(**_: Any) -> None:
    # solo/threads pools run tasks in the main process.
    runner.close()


_default_app: Celery | None = None


def get_celery_app() -> Celery:
    """The production Celery app, built lazily from environment settings (process singleton)."""
    global _default_app  # noqa: PLW0603 - intentional lazy process singleton
    if _default_app is None:
        _default_app = create_celery_app(get_settings())
    return _default_app


def __getattr__(name: str) -> Celery:
    # Lazy so importing this module (e.g. in tests) doesn't require the full environment.
    # `celery -A nexus.worker` resolves `nexus.worker.celery_app` (or `app`).
    if name in {"celery_app", "app"}:
        return get_celery_app()
    raise AttributeError(name)
