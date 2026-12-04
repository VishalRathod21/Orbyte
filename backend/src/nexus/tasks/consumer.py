"""A per-worker (shared) prefetch window for the agent-worker (Milestone 2, workstream A).

SUPERSEDED (Milestone 2.1): no worker uses this step any more. Approval resumes have their own
worker pool (the agent-resume-worker, ``--queues=agents_priority``), and no worker consumes two
agent queues, so nothing depends on RabbitMQ's deprecated global QoS. Kept only because deleting
files needs the owner's approval; it is not registered in ``create_celery_app``.

The agent-worker consumes two queues: ``agents_priority`` (approval resumes) and ``agents``
(runs and evaluations). On RabbitMQ 4.x Celery applies ``worker_prefetch_multiplier`` per
*consumer* (kombu reports the spec's semantics there), so a worker on two queues could hold one
message from each. A busy worker would then reserve a resume (or a normal task) behind its running
task while another worker sits idle. Measured on RabbitMQ 4.0 with two workers: the resume waited
for the busy worker's whole remaining task, 8 times out of 8 (docs/reports/milestone-2/).

For a worker that consumes ``agents_priority``, :class:`SharedPrefetch` (a consumer bootstep that
runs after Celery's task consumer is set up, before it starts consuming) replaces the window with
a *global* (per-channel) one: the worker's consumers share it, so the worker holds at most
``concurrency * prefetch_multiplier`` messages in total (1 for the agent-worker), and a message is
only delivered to a worker with a free slot. The window is still Celery's ``QoS`` object, so
Celery's own adjustments (it widens the window while it holds a countdown retry, e.g. a lock wait)
keep working. Every other worker keeps Celery's default.

Global QoS is a deprecated RabbitMQ feature (``global_qos``: permitted by default in 4.0). If a
future RabbitMQ denies it, the broker refuses ``basic.qos`` and the agent-worker cannot consume;
``tests/integration/test_agents_priority_queue.py`` checks the behaviour against the pinned broker
image so an upgrade is caught before deployment (docs/background-tasks.md).
"""

from __future__ import annotations

from typing import Any, Final

from celery import bootsteps
from celery.worker.consumer.tasks import Tasks
from kombu.common import QoS

from nexus.core.logging import get_logger

log = get_logger(__name__)

# Workers consuming any of these queues share one prefetch window across all their queues.
SHARED_PREFETCH_QUEUES: Final = frozenset({"agents_priority"})


def shared_prefetch(consumed: set[str] | frozenset[str]) -> bool:
    """Whether a worker consuming these queues needs one prefetch window for all of them."""
    return bool(SHARED_PREFETCH_QUEUES & set(consumed))


class SharedPrefetch(bootsteps.StartStopStep):  # type: ignore[misc]  # celery is untyped
    """Replace the per-consumer prefetch window with one global window (agent-worker only)."""

    requires = (Tasks,)  # after the task consumer exists; consuming starts later (Evloop: last)

    def start(self, c: Any) -> None:
        consumed = set(c.app.amqp.queues.consume_from)
        if not shared_prefetch(consumed):
            return
        consumer = c.task_consumer
        # No per-consumer window for the consumers created next (basic.consume comes later)...
        consumer.qos(prefetch_count=0, apply_global=False)

        def set_prefetch_count(prefetch_count: int) -> Any:
            return consumer.qos(prefetch_count=prefetch_count, apply_global=True)

        # ...and one window for the whole channel, still managed by Celery.
        c.qos_global = True
        c.qos = QoS(
            set_prefetch_count, c.initial_prefetch_count,
            max_prefetch=c.app.conf.worker_eta_task_limit,
        )  # fmt: skip
        c.qos.update()
        log.info(
            "worker_shared_prefetch", queues=sorted(consumed), prefetch=c.initial_prefetch_count
        )
