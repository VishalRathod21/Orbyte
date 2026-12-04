"""Celery application construction: broker, queues, routing (moved from ``nexus.worker`` in G2.2).

Lives in the tasks layer so that both entrypoints can build the same app: ``nexus.worker`` runs it,
and ``nexus.main`` (the API) uses it only to *publish* tenant tasks. The two entrypoints may not
import each other (import-linter), so the shared construction can't stay in ``nexus.worker``,
which re-exports everything here unchanged.

Delivery semantics: tasks are acknowledged *after* execution (``acks_late``) and re-queued if the
worker process dies (``task_reject_on_worker_lost``), so tasks must be idempotent. Every work queue
has a dead-letter exchange: messages rejected with ``requeue=False`` land in ``dlq.<queue>`` for
inspection instead of being lost or retried forever.
"""

from __future__ import annotations

from celery import Celery
from kombu import Connection, Exchange, Queue

from nexus.core.config import Settings

WORK_EXCHANGE = Exchange("nexus", type="direct", durable=True)
DEAD_LETTER_EXCHANGE = Exchange("nexus.dlx", type="direct", durable=True)
# Queue names are fixed now: RabbitMQ refuses to redeclare a queue with different arguments.
# ingest_bulk (G3.5 C): the range chain of large documents, consumed by the ingest-worker too.
# agents_priority (Milestone 2): approval resumes, consumed only by the agent-resume-worker
# (Milestone 2.1).
# retention (Milestone 4.1): sweeps and document purges, consumed only by the retention-worker,
# the one process with the purge role's credentials.
# Appended (never reordered): every queue is declared with the same arguments as before.
WORK_QUEUES = (
    "default", "ingest", "agents", "evals", "ingest_bulk", "agents_priority", "retention",
)  # fmt: skip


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
        # Routing lives in one place (per-task `queue=` is deprecated in Celery 5.7). Glob routes
        # are matched in order, so the more specific pattern comes first.
        task_routes={
            "nexus.system.*": {"queue": "default"},
            # Milestone 4.1: only the retention-worker (nexus_purge credentials) consumes these.
            "nexus.retention.*": {"queue": "retention"},
            "nexus.tenant.documents.index_range": {"queue": "ingest_bulk"},
            "nexus.tenant.documents.screen_large": {"queue": "ingest_bulk"},
            # Re-screening needs no embedding model (G3.5 A3): the general worker runs it.
            "nexus.tenant.documents.rescreen": {"queue": "default"},
            # The shadow judge calls a model and needs no embedder (ADR-0040): general worker.
            "nexus.tenant.documents.judge": {"queue": "default"},
            "nexus.tenant.documents.*": {"queue": "ingest"},
            # Milestone 2: an approval resume follows a human decision and must not wait behind
            # a backlog of new runs and evaluations. Its own queue has its own worker pool (the
            # agent-resume-worker, Milestone 2.1); its retries and lock waits re-publish to the
            # same queue. Must stay before agents.*.
            "nexus.tenant.agents.resume": {"queue": "agents_priority"},
            # Agent runs search documents: only the agent-worker consumes them (ADR-0044).
            "nexus.tenant.agents.*": {"queue": "agents"},
            # Evaluations also embed queries (ADR-0047): the agent-worker runs them too.
            "nexus.tenant.evals.*": {"queue": "agents"},
            "nexus.tenant.*": {"queue": "default"},
        },
        # logging is configured by us (see setup_logging handler)
        worker_hijack_root_logger=False,
        imports=(
            "nexus.tasks.system",
            "nexus.tasks.tenant",
            "nexus.tasks.documents",
            "nexus.tasks.agents",
            "nexus.tasks.evaluations",
            "nexus.tasks.retention",
            "nexus.tasks.dispatch",
        ),
    )
    if settings.scheduler_tick_seconds > 0:
        # Milestone 5: the durable schedule. Beat only publishes the tick; what is due, what ran
        # and what failed lives in the database (scheduled_jobs, scheduled_job_runs). A doubled
        # tick (two beats) is harmless: each due job is claimed once.
        tick = float(settings.scheduler_tick_seconds)
        app.conf.beat_schedule = {
            "scheduler-tick": {
                "task": "nexus.system.scheduler_tick",
                "schedule": tick,
                "options": {"expires": tick},
            },
        }
        return app
    # Legacy (NEXUS_SCHEDULER_TICK_SECONDS=0): beat publishes the retention jobs directly.
    if settings.retention_sweep_interval_seconds > 0:
        # Milestone 4.1: the only scheduled task. Beat publishes; the retention-worker runs it.
        # A sweep is idempotent, so a missed or doubled publication is harmless.
        app.conf.beat_schedule = {
            "retention-sweep": {
                "task": "nexus.retention.sweep",
                "schedule": float(settings.retention_sweep_interval_seconds),
                "options": {"expires": float(settings.retention_sweep_interval_seconds)},
            },
        }
    if settings.retention_ledger_flush_interval_seconds > 0:
        # Milestone 4.1 closure: deletion events reach the ledger bucket within this interval
        # (and right after every purge); idempotent, so a doubled publication is harmless.
        interval = float(settings.retention_ledger_flush_interval_seconds)
        app.conf.beat_schedule = {
            **(app.conf.beat_schedule or {}),
            "retention-ledger-flush": {
                "task": "nexus.retention.flush_ledger",
                "schedule": interval,
                "options": {"expires": interval},
            },
        }
    return app
