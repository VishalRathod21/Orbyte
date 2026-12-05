"""Milestone 2.1: approval resumes on their own worker pool, on a real RabbitMQ 4.0 broker.

Production shape, scaled down: two agent-workers consume ``agents`` and one agent-resume-worker
consumes ``agents_priority``, each with the production settings (``create_celery_app``: acks_late,
prefetch multiplier 1; threads pool, concurrency 1) and Celery's stock consumer (no global QoS).
Test tasks run on a throwaway broker, one virtual host per test. The tests pin:

* the declaration: ``agents_priority`` and ``dlq.agents_priority`` with the dead-letter
  arguments every work queue has;
* each pool consumes only its own queue, with a per-consumer window of one message;
* a resume starts at once behind a substantial backlog, several simultaneous resumes are served
  in order by the reserved pool, and normal work keeps its full rate under sustained resume
  traffic;
* a crashed resume worker: the message is redelivered to the restarted resume worker, and the
  agent-workers never take it;
* retries (lock waits, transient errors) re-publish to the queue the task came from.

The tenant tasks themselves (authorization, leases, fencing, idempotency keys, duplicate resumes,
crash recovery) run through ``agents_priority`` in the existing suites, whose in-process worker
consumes every work queue, and on the real stack (docs/reports/milestone-2.1).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from testcontainers.rabbitmq import RabbitMqContainer

from nexus.tasks.app import WORK_QUEUES, create_celery_app, declare_dead_letter_topology
from tests.conftest import build_settings
from tests.integration.conftest import RABBITMQ_IMAGE

BACKEND = Path(__file__).resolve().parents[2]
# Measurements for the report: run with -o log_cli=true --log-cli-level=INFO to see them.
log = logging.getLogger("m21")


class Recorder:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def add(self, **row: Any) -> None:
        with self.lock:
            self.rows.append(row)

    def tags(self) -> set[str]:
        with self.lock:
            return {r["tag"] for r in self.rows}

    def row(self, tag: str) -> dict[str, Any]:
        with self.lock:
            return next(r for r in self.rows if r["tag"] == tag)

    def wait(self, tags: set[str], limit: float = 120) -> None:
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if tags <= self.tags():
                return
            time.sleep(0.05)
        raise AssertionError(f"not executed in time: {sorted(tags - self.tags())}")


@pytest.fixture(scope="module")
def broker() -> Iterator[RabbitMqContainer]:
    password = secrets.token_urlsafe(12)
    with RabbitMqContainer(RABBITMQ_IMAGE, username="nexus", password=password) as container:
        container.base = (
            f"amqp://nexus:{password}@{container.get_container_host_ip()}:"
            f"{container.get_exposed_port(5672)}"
        )
        yield container


def _vhost(broker: RabbitMqContainer) -> str:
    """A fresh virtual host per test: nothing a previous test left consuming can interfere."""
    name = f"m21-{secrets.token_hex(4)}"
    for cmd in (["add_vhost", name], ["set_permissions", "-p", name, "nexus", ".*", ".*", ".*"]):
        assert broker.exec(["rabbitmqctl", "-q", *cmd]).exit_code == 0
    return name


def _app(url: str, recorder: Recorder) -> Celery:
    settings = build_settings(celery_broker_url=url, celery_result_backend="cache+memory://")
    app = create_celery_app(settings)

    @app.task(name="m2.work", bind=True, ignore_result=True, shared=False)
    def work(self: Any, tag: str, seconds: float, sent: float) -> None:
        info = self.request.delivery_info
        recorder.add(tag=tag, start=time.time(), wait=time.time() - sent,
                     queue=info.get("routing_key"),
                     redelivered=info.get("redelivered"))  # fmt: skip
        time.sleep(seconds)

    @app.task(name="m2.retry_once", bind=True, ignore_result=True, shared=False)
    def retry_once(self: Any, tag: str) -> None:
        recorder.add(tag=f"{tag}:{self.request.retries}", start=time.time(), wait=0.0,
                     queue=self.request.delivery_info.get("routing_key"))  # fmt: skip
        if self.request.retries == 0:
            raise self.retry(countdown=0.2, max_retries=1)

    import celery.contrib.testing.tasks  # noqa: F401  (celery.ping)

    declare_dead_letter_topology(app)
    return app


def _send(app: Celery, queue: str, tag: str, seconds: float) -> None:
    app.send_task("m2.work", kwargs={"tag": tag, "seconds": seconds, "sent": time.time()},
                  queue=queue)  # fmt: skip


def _worker(app: Celery, queue: str, name: str) -> Any:
    # use_eventloop=False: Celery's event loop is one per PROCESS (kombu's get_event_loop), and on
    # Linux every worker uses it. Production runs one worker per process; this fixture runs three
    # in one, so they would share a loop and read each other's sockets. A worker being stopped
    # then waits forever for a basic.cancel-ok that another worker's thread consumed, its stop
    # times out, Celery leaves its process-wide terminate flag set, and the next start_worker
    # blocks in ensure_started (it has no timeout): the whole run hung at this file on CI.
    # Without the shared loop each worker reads only its own connection. Celery already does
    # this on Windows, which is why the hang never appeared there. Consumers, acknowledgement
    # and prefetch are unchanged.
    return start_worker(
        app, pool="threads", concurrency=1, queues=[queue],
        hostname=f"{name}-{secrets.token_hex(3)}@test", perform_ping_check=False,
        shutdown_timeout=30, use_eventloop=False,
    )  # fmt: skip


class Pools:
    def __init__(self, app: Celery, recorder: Recorder, where: tuple[RabbitMqContainer, str],
                 url: str) -> None:  # fmt: skip
        self.app, self.recorder, self.where, self.url = app, recorder, where, url


@pytest.fixture
def pools(broker: RabbitMqContainer, request: pytest.FixtureRequest) -> Iterator[Pools]:
    """Two agent-workers on `agents`; one agent-resume-worker on `agents_priority` unless the
    test asks for none (``indirect`` param False)."""
    with_resume_worker = getattr(request, "param", True)
    recorder = Recorder()
    vhost = _vhost(broker)
    url = f"{broker.base}/{vhost}"
    app = _app(url, recorder)
    with app.connection_for_write() as conn:
        for queue in app.conf.task_queues:  # what a worker declares at start
            queue(conn.default_channel).declare()
    with ExitStack() as stack:
        for n in (1, 2):
            stack.enter_context(_worker(app, "agents", f"agent{n}"))
        if with_resume_worker:
            stack.enter_context(_worker(app, "agents_priority", "resume"))
        time.sleep(2)  # consumers registered
        yield Pools(app, recorder, (broker, vhost), url)


def _list(where: tuple[RabbitMqContainer, str], *args: str) -> list[list[str]]:
    broker, vhost = where
    out = broker.exec(["rabbitmqctl", "-q", *args[:1], "-p", vhost, *args[1:]]).output.decode()
    return [line.split("\t") for line in out.splitlines()[1:] if line.strip()]


def _ready(where: tuple[RabbitMqContainer, str], queue: str) -> int:
    rows = {r[0]: r[1] for r in _list(where, "list_queues", "name", "messages_ready")}
    return int(rows[queue])


def test_the_priority_queue_and_its_dead_letter_queue_are_declared(pools: Pools) -> None:
    queues = {row[0]: row[1:] for row in _list(pools.where, "list_queues", "name", "durable",
                                                "arguments")}  # fmt: skip
    assert "agents_priority" in queues
    assert "dlq.agents_priority" in queues
    durable, arguments = queues["agents_priority"]
    assert durable == "true"
    assert "nexus.dlx" in arguments
    assert "agents_priority" in arguments
    assert set(WORK_QUEUES) <= set(queues)


def test_each_pool_consumes_only_its_own_queue(pools: Pools) -> None:
    """No worker consumes both agent queues, and no deprecated global QoS is involved: every
    consumer has Celery's stock per-consumer window of one message."""
    rows = _list(pools.where, "list_consumers", "queue_name", "channel_pid", "prefetch_count")
    by_queue: dict[str, list[list[str]]] = {}
    for row in rows:
        by_queue.setdefault(row[0], []).append(row)
    assert len(by_queue["agents"]) == 2
    assert len(by_queue["agents_priority"]) == 1
    assert {r[2] for r in rows if r[0] in ("agents", "agents_priority")} == {"1"}
    resume_channel = by_queue["agents_priority"][0][1]
    assert resume_channel not in {r[1] for r in by_queue["agents"]}


def test_a_resume_starts_at_once_behind_a_substantial_backlog(pools: Pools) -> None:
    app, recorder = pools.app, pools.recorder
    for j in range(30):  # 15 s of work for the two agent-workers
        _send(app, "agents", f"b{j}", 1.0)
    waits, backlog_left = [], []
    for k in range(5):
        time.sleep(1.5)
        _send(app, "agents_priority", f"resume{k}", 0.2)
        recorder.wait({f"resume{k}"}, limit=10)
        waits.append(recorder.row(f"resume{k}")["wait"])
        backlog_left.append(_ready(pools.where, "agents"))
    log.info(f"M21 backlog: resume waits {[round(w, 3) for w in waits]}, "
          f"agents ready at each resume {backlog_left}")  # fmt: skip
    assert max(waits) < 1.0, waits
    assert min(backlog_left) > 0, backlog_left  # the backlog was still there: it went first
    recorder.wait({f"b{j}" for j in range(30)})


def test_simultaneous_resumes_are_served_in_order_by_the_reserved_pool(pools: Pools) -> None:
    app, recorder = pools.app, pools.recorder
    for j in range(30):
        _send(app, "agents", f"b{j}", 1.0)
    time.sleep(0.5)
    for k in range(4):
        _send(app, "agents_priority", f"r{k}", 0.5)
    recorder.wait({f"r{k}" for k in range(4)}, limit=20)
    waits = [recorder.row(f"r{k}")["wait"] for k in range(4)]
    left = _ready(pools.where, "agents")
    log.info(f"M21 simultaneous: waits {[round(w, 3) for w in waits]}, agents ready after {left}")
    for k, wait in enumerate(waits):
        assert wait < 0.5 * k + 1.0, waits  # only the earlier resumes go before it
    assert left > 0  # all four were done while normal work was still queued
    assert {recorder.row(f"r{k}")["queue"] for k in range(4)} == {"agents_priority"}
    recorder.wait({f"b{j}" for j in range(30)})


def _normal_round(pools: Pools, prefix: str, *, resume_traffic: bool) -> tuple[float, int]:
    app, recorder = pools.app, pools.recorder
    start = time.time()
    for j in range(12):
        _send(app, "agents", f"{prefix}{j}", 0.5)
    sent = 0
    done = {f"{prefix}{j}" for j in range(12)}
    while not done <= recorder.tags():
        if resume_traffic:  # keep ~4 resumes always waiting
            started = sum(1 for t in recorder.tags() if t.startswith(f"{prefix}p"))
            while sent - started < 4:
                _send(app, "agents_priority", f"{prefix}p{sent}", 0.5)
                sent += 1
        time.sleep(0.05)
        assert time.time() - start < 60
    elapsed = time.time() - start  # until the last normal task started
    recorder.wait({f"{prefix}p{i}" for i in range(sent)})
    time.sleep(1.0)  # the last tasks finish before the next round
    return elapsed, sent


def test_normal_work_keeps_its_full_rate_under_sustained_resume_traffic(pools: Pools) -> None:
    quiet, _ = _normal_round(pools, "q", resume_traffic=False)
    busy, resumes = _normal_round(pools, "s", resume_traffic=True)
    log.info(f"M21 sustained: 12 normal tasks in {quiet:.2f} s quiet, {busy:.2f} s with "
          f"{resumes} resumes flowing")  # fmt: skip
    assert resumes >= 8
    assert busy < quiet * 1.25 + 0.5, (quiet, busy)  # the agent-workers are not shared


_CRASH_WORKER = """
import json, sys, time
from nexus.tasks.app import create_celery_app
from tests.conftest import build_settings

url, out = sys.argv[1], sys.argv[2]
app = create_celery_app(build_settings(celery_broker_url=url,
                                       celery_result_backend="cache+memory://"))

@app.task(name="m2.work", bind=True, ignore_result=True)
def work(self, tag, seconds, sent):
    with open(out, "a", encoding="utf-8") as f:
        f.write(json.dumps({"tag": tag, "start": time.time()}) + "\\n")
    time.sleep(seconds)

app.worker_main(["worker", "--pool=threads", "--concurrency=1", "--queues=agents_priority",
                 "--loglevel=WARNING", "--without-gossip", "--without-mingle",
                 "--hostname=resume-crash@test"])
"""


@pytest.mark.parametrize("pools", [False], indirect=True)
def test_a_crashed_resume_worker_redelivers_to_the_resume_pool_only(
    pools: Pools, tmp_path: Path
) -> None:
    app, recorder = pools.app, pools.recorder
    script, out = tmp_path / "resume_worker.py", tmp_path / "started.jsonl"
    script.write_text(_CRASH_WORKER, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(BACKEND)}
    proc = subprocess.Popen(  # noqa: S603 - our interpreter and our script
        [sys.executable, str(script), pools.url, str(out)],
        cwd=BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        _send(app, "agents_priority", "crash", 6)  # killed long before it ends
        while not (out.exists() and out.read_text(encoding="utf-8").strip()):
            assert time.monotonic() < deadline, "the resume worker never started the task"
            assert proc.poll() is None, "the resume worker exited"
            time.sleep(0.1)
        assert json.loads(out.read_text(encoding="utf-8").splitlines()[0])["tag"] == "crash"
    finally:
        proc.kill()  # abrupt: no acknowledgement, the connection drops
        proc.wait(timeout=30)
    # While the resume pool is down, the idle agent-workers never take the resume.
    end = time.monotonic() + 15
    while _ready(pools.where, "agents_priority") != 1:
        assert time.monotonic() < end, "the unacknowledged resume was not requeued"
        time.sleep(0.2)
    time.sleep(3)
    assert "crash" not in recorder.tags()
    assert _ready(pools.where, "agents_priority") == 1
    restarted = time.time()
    with _worker(app, "agents_priority", "resume-restarted"):
        recorder.wait({"crash"}, limit=30)
        row = recorder.row("crash")
        log.info(f"M21 crash: redelivered {row['start'] - restarted:.2f} s after the resume "
              f"worker restarted")  # fmt: skip
        assert row["redelivered"] is True  # the same message, not a new one


def test_a_retry_is_republished_to_the_queue_it_came_from(pools: Pools) -> None:
    app, recorder = pools.app, pools.recorder
    app.send_task("m2.retry_once", kwargs={"tag": "rt"}, queue="agents_priority")
    recorder.wait({"rt:0", "rt:1"})
    assert recorder.row("rt:0")["queue"] == "agents_priority"
    assert recorder.row("rt:1")["queue"] == "agents_priority"
