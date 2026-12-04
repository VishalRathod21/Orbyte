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

from nexus.core.async_runner import runner
from nexus.core.config import Settings, get_settings
from nexus.core.logging import configure_logging, get_logger

# App construction moved to nexus.tasks.app in G2.2 (the API builds the same app to publish tasks);
# re-exported here unchanged.
from nexus.tasks.app import (
    DEAD_LETTER_EXCHANGE,
    WORK_EXCHANGE,
    WORK_QUEUES,
    build_dead_letter_queues,
    build_work_queues,
    create_celery_app,
    declare_dead_letter_topology,
)

__all__ = [
    "DEAD_LETTER_EXCHANGE",
    "WORK_EXCHANGE",
    "WORK_QUEUES",
    "build_dead_letter_queues",
    "build_work_queues",
    "create_celery_app",
    "declare_dead_letter_topology",
    "get_celery_app",
]

log = get_logger(__name__)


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
    # solo/threads pools run tasks in the main process. The threads pool (ingest-worker) has already
    # waited for its task threads to finish here; their loops are closed too.
    runner.close()
    runner.close_finished_threads()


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
