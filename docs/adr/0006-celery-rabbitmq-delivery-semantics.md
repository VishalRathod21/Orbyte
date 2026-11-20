# ADR-0006: Celery on RabbitMQ — at-least-once delivery and dead-letter queues

- **Status:** Accepted (implemented in M0)
- **Date:** 2026-11-21

## Context
Tasks here are long-running (ingestion of large files, agent runs) and expensive (LLM tokens). Losing
a task is bad; silently executing it twice can be worse. With Redis as broker, a long task can be
redelivered when the visibility timeout expires even though the first worker is still running it.

## Decision
- **RabbitMQ** is the broker; **Redis** is the result backend.
- Configuration (`nexus/worker.py`):
  - `task_acks_late=True`, `task_reject_on_worker_lost=True`, `worker_prefetch_multiplier=1`.
    A message is acknowledged only after completion, and re-queued if the worker process dies.
  - `worker_cancel_long_running_tasks_on_connection_loss=True`.
  - Publisher confirms, JSON-only serialization (never pickle).
  - Fixed durable queues `default`, `ingest`, `agents`, `evals`, each routed through a direct
    exchange. Routing is centralized in `task_routes`; the per-task `queue=` option is deprecated
    in Celery 5.7.
  - Every work queue declares `x-dead-letter-exchange=nexus.dlx`. Messages rejected with
    `requeue=False` go to `dlq.<queue>`.
  - The dead-letter queues are declared at worker init and are **never consumed** by workers, so
    poison messages are not re-executed. Operators inspect them.
- Consequence for all tasks: **they must be idempotent.** At-least-once delivery means duplicates
  are possible. Task payloads carry IDs (plus `tenant_id`), never data.
- Task names are explicit wire contracts (`nexus.<module>.<action>`).

## Consequences
- Verified by integration tests against real RabbitMQ: ping round trip, queues declared with
  dead-letter arguments, and a rejected message landing in `dlq.default`.
- Queue arguments are effectively immutable: RabbitMQ refuses to redeclare a queue with different
  arguments. Changing them requires a migration plan (new queue name).
- Note: tasks that *raise* are acknowledged (marked FAILURE), not dead-lettered. Dead-lettering is
  for explicit `Reject(requeue=False)`. Retries use Celery's retry mechanism.
- Classic queues are used for now. Quorum queues are a possible future hardening; they require
  care with Celery's global QoS.

## Alternatives considered
- **Redis as broker:** simpler, but weaker guarantees for long tasks (visibility-timeout
  redelivery).
- **Kafka:** log replay is not needed; it is the wrong tool for task queues.
