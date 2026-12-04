# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Milestone 2, workstream B: evaluations run as a chain of bounded batches.

Through the in-process worker (``worker_app``) with a small batch size, so a few cases already span
several batches. Covers: a run smaller than one batch, several batches, 500 cases, a crashed
(killed) batch resumed by its redelivery, a completed batch delivered again, its successor
published twice, cancellation between batches, a failing batch, two runs interleaving, and
exactly-once scoring everywhere (one result and one model call per case).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

import nexus.tasks.documents as document_tasks
import nexus.tasks.evaluations as eval_tasks
from nexus.modules.evaluations import repository as eval_repo
from nexus.modules.evaluations.executor import EvaluationExecutor, batch_size
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.service import build_gateway_service
from nexus.tasks.base import worker_container as base_worker_container
from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_documents_ingestion import WORKER_REDIS_DB, worker_app  # noqa: F401
from tests.integration.test_evaluations import (  # noqa: F401 - held is a fixture
    F1_LEASE,
    _eval_context,
    held,
    reply,
    wait_run,
)
from tests.integration.test_rag_api import (  # noqa: F401
    MODELS_TOML,
    PLAN,
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    ready,
    upstream,
)

BATCH = 3


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "developer", "member", "viewer"))


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "developer", "member", "viewer"))


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, request: pytest.FixtureRequest) -> Any:
    """Like test_evaluations.worker, with ``NEXUS_EVAL_BATCH_CASES`` set (default 3)."""
    routes = tmp_path / "eval-models.toml"
    routes.write_text(MODELS_TOML, encoding="utf-8")
    size = int(getattr(request, "param", BATCH))
    state: dict[str, Any] = {"provider": FakeProvider(), "containers": {}}

    class _Container:
        def __init__(self, real: Any, settings: Any) -> None:
            self._real = real
            self.settings = settings

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    async def container() -> Any:
        loop = id(asyncio.get_running_loop())
        if state["containers"].get(loop) is None:
            real = await base_worker_container()
            settings = real.settings.model_copy(update={
                "llm_models_file": routes, "llm_groq_api_key": None, "rag_model_alias": "echo",
                "eval_batch_cases": size,
            })  # fmt: skip
            state["containers"][loop] = _Container(real, settings)
        return state["containers"][loop]

    def gateway(settings: Any, db: Any, redis: Any = None) -> Any:
        service = build_gateway_service(settings, db, redis)
        service.providers["fake"] = state["provider"]
        return service

    monkeypatch.setattr(eval_tasks, "worker_container", container)
    monkeypatch.setattr(document_tasks, "build_gateway_service", gateway)
    monkeypatch.setattr(document_tasks, "_gateways", {})
    monkeypatch.setattr(eval_tasks, "_executors", {})
    return state


def make_dataset(org: Org, n: int, document: str | None = None) -> dict[str, Any]:
    cases = [
        {"question": f"When does the launch move? (case {i})",
         **({"expected_documents": [document]} if document else {})}
        for i in range(1, n + 1)
    ]  # fmt: skip
    resp = org.post("/v1/evals/datasets", "developer",
                    json={"name": f"batch-{uuid.uuid4().hex[:6]}", "cases": cases})  # fmt: skip
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def start(org: Org, data: dict[str, Any]) -> str:
    resp = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={})
    assert resp.status_code == 202, resp.text
    return str(resp.json()["id"])


def assert_each_case_once(run: dict[str, Any], n: int) -> None:
    positions = [r["position"] for r in run["results"]]
    assert positions == list(range(1, n + 1)), positions  # ordered, each case exactly once
    assert run["summary"]["cases"] == n


def _redis(redis_url: str) -> Any:
    import redis as sync_redis

    return sync_redis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")


def batch_keys(redis_url: str, org: Org, run_id: str) -> list[str]:
    client_ = _redis(redis_url)
    try:
        pattern = f"nexus:tt:{org.tenant_id}:{eval_tasks.EVAL_BATCH_TASK}:eval:{run_id}:*:done"
        return sorted(k.decode() for k in client_.scan_iter(pattern))
    finally:
        client_.close()


def send_batch(worker_app: Any, org: Org, run_id: str, first: int, size: int = BATCH) -> Any:
    return worker_app.send_task(eval_tasks.EVAL_BATCH_TASK, kwargs={
        "tenant_id": str(org.tenant_id), "run_id": run_id, "start": first, "size": size,
        "idempotency_key": f"eval:{run_id}:{first}",
    })  # fmt: skip


def scored_first(client: Any, org: Org, data: dict[str, Any], upto: int) -> str:
    """A queued run (dispatch held) and what crashed deliveries left: ``running``, cases 1..upto
    scored (latency 4242 marks them)."""
    run_id = start(org, data)
    cases = org.get(f"/v1/evals/datasets/{data['id']}", "member").json()["cases"]

    async def crashed() -> None:
        async with client.app.state.evaluations.db.scoped(_eval_context(org)) as session:
            await eval_repo.set_status(session, uuid.UUID(run_id), "running")
            for case in cases[:upto]:
                await eval_repo.insert_result(
                    session, uuid.UUID(run_id), uuid.UUID(case["id"]), answer_status="answered",
                    answer="The launch moves to the ninth of March [S1].", retrieved=[],
                    retrieval_hit=None, passed=True, failures=[], latency_ms=4242,
                )  # fmt: skip

    client.portal.call(crashed)
    return run_id


# ================================================================== the batch size rule


@pytest.mark.parametrize(
    ("configured", "deadline", "expected"),
    [(10, 60, 10), (25, 60, 17), (25, 120, 9), (10, 600, 1), (25, 600, 1), (1, 1, 1)],
)
def test_the_batch_size_fits_twenty_minutes_of_timeouts(
    configured: int, deadline: float, expected: int
) -> None:
    assert batch_size(configured, deadline) == expected
    assert batch_size(configured, deadline) * (deadline + 10) <= 1200 or expected == 1


# ================================================================== through the worker


def test_an_evaluation_smaller_than_one_batch_runs_in_one_task(
    client: Any, org: Org, worker: dict[str, Any], redis_url: str
) -> None:
    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider([reply("ninth of March [S1].")] * 2)
    run = wait_run(org, start(org, make_dataset(org, 2, document)))
    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 2)
    assert len(provider.calls) == 2
    assert batch_keys(redis_url, org, run["id"]) == []  # no follow-up batch was published


def test_an_evaluation_spanning_several_batches_scores_each_case_once(
    client: Any, org: Org, worker: dict[str, Any], redis_url: str
) -> None:
    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider()
    run = wait_run(org, start(org, make_dataset(org, 8, document)), timeout=120)
    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 8)
    assert len(provider.calls) == 8  # one model call per case
    # cases 1-3 in evals.run, then batches starting at 4 and 7 (each recorded as done)
    keys = batch_keys(redis_url, org, run["id"])
    assert [k.split(":")[-2] for k in keys] == ["4", "7"]


@pytest.mark.parametrize("worker", [25], indirect=True)
def test_a_500_case_evaluation_runs_in_bounded_batches_exactly_once(
    client: Any, org: Org, worker: dict[str, Any], redis_url: str
) -> None:
    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider()
    run = wait_run(org, start(org, make_dataset(org, 500, document)), timeout=900)
    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 500)
    assert len(provider.calls) == 500
    size = batch_size(25, 60)  # 25 configured, lowered to 17 for the route's 60 s deadline
    assert size == 17
    followups = [int(k.split(":")[-2]) for k in batch_keys(redis_url, org, run["id"])]
    assert sorted(followups) == list(range(1 + size, 501, size))  # 29 batches after evals.run


def test_a_killed_batch_is_resumed_once_by_its_redelivery(
    client: Any, org: Org, worker: dict[str, Any], held: list[uuid.UUID], worker_app: Any,
    redis_url: str,
) -> None:  # fmt: skip
    """The batch at 4 was killed after scoring case 4 (its lock lease left behind, never renewed).
    Its message is redelivered (twice here): one delivery waits for the lease to lapse, scores
    only cases 5 and 6 and ends the run; the other replays the recorded result."""
    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider()
    data = make_dataset(org, 6, document)
    run_id = scored_first(client, org, data, upto=4)
    lock = _redis(redis_url)
    key = f"nexus:tt:{org.tenant_id}:{eval_tasks.EVAL_BATCH_TASK}:eval:{run_id}:4:lock"
    lock.set(key, "token-of-a-killed-worker", ex=F1_LEASE)
    try:
        started = time.monotonic()
        first, second = (
            send_batch(worker_app, org, run_id, 4),
            send_batch(worker_app, org, run_id, 4),
        )
        run = wait_run(org, run_id, timeout=120)
        assert run["status"] == "succeeded", run
        assert first.get(timeout=60) == second.get(timeout=60)
        assert time.monotonic() - started >= F1_LEASE - 2  # waited for the dead lease
        assert_each_case_once(run, 6)
        assert [r["latency_ms"] for r in run["results"][:4]] == [4242] * 4  # kept, not redone
        assert len(provider.calls) == 2  # only cases 5 and 6
        assert lock.get(key) is None
    finally:
        lock.close()


def test_a_completed_batch_delivered_again_changes_nothing(
    client: Any, org: Org, worker: dict[str, Any], worker_app: Any, redis_url: str
) -> None:
    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider()
    run_id = start(org, make_dataset(org, 6, document))
    before = wait_run(org, run_id)
    assert before["status"] == "succeeded", before
    calls = len(provider.calls)
    # with its done marker (replayed) and without it (evicted from Redis: the run has ended)
    send_batch(worker_app, org, run_id, 4).get(timeout=60)
    client_ = _redis(redis_url)
    try:
        for k in client_.scan_iter(f"nexus:tt:{org.tenant_id}:*:eval:{run_id}*"):
            client_.delete(k)
    finally:
        client_.close()
    assert send_batch(worker_app, org, run_id, 4).get(timeout=60)["status"] == "skipped"
    after = org.get(f"/v1/evals/runs/{run_id}", "member").json()
    assert after == before
    assert len(provider.calls) == calls


def test_a_next_batch_published_twice_runs_once(
    client: Any, org: Org, worker: dict[str, Any], held: list[uuid.UUID], worker_app: Any,
    redis_url: str,
) -> None:  # fmt: skip
    """Duplicate scheduling: the batch at 4 published twice at once (a redelivered predecessor
    publishes the same successor with the same key)."""
    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider()
    run_id = scored_first(client, org, make_dataset(org, 9, document), upto=3)
    first, second = send_batch(worker_app, org, run_id, 4), send_batch(worker_app, org, run_id, 4)
    run = wait_run(org, run_id, timeout=120)
    assert run["status"] == "succeeded", run
    assert first.get(timeout=60) == second.get(timeout=60)  # one ran, the other replayed
    assert_each_case_once(run, 9)
    assert len(provider.calls) == 6  # cases 4-9, once each
    assert [k.split(":")[-2] for k in batch_keys(redis_url, org, run_id)] == ["4", "7"]


def test_a_run_cancelled_between_batches_stops_at_the_next_batch(
    client: Any, org: Org, worker: dict[str, Any], redis_url: str
) -> None:
    """The run is cancelled (through the API) while the first batch's last case is answered:
    that case is still recorded, the published next batch finds the run cancelled and stops."""
    import threading

    document = ready(org, PLAN)
    reached, release = threading.Event(), threading.Event()

    class PauseOnThirdCase(FakeProvider):
        async def complete(self, request: Any, *, time_left: float) -> Any:
            result = await super().complete(request, time_left=time_left)
            if len(self.calls) == 3:  # the last case of the first batch
                reached.set()
                await asyncio.to_thread(release.wait, 60)
            return result

    worker["provider"] = provider = PauseOnThirdCase()
    run_id = start(org, make_dataset(org, 9, document))
    assert reached.wait(60)
    cancelled = org.post(f"/v1/evals/runs/{run_id}/cancel", "developer")
    assert cancelled.status_code == 200, cancelled.text
    release.set()
    deadline = time.monotonic() + 60
    while not batch_keys(redis_url, org, run_id) and time.monotonic() < deadline:
        time.sleep(0.3)  # the published next batch ran (and did nothing)
    after = org.get(f"/v1/evals/runs/{run_id}", "member").json()
    assert after["status"] == "cancelled", after
    assert len(after["results"]) == 3  # the first batch's cases only
    assert len(provider.calls) == 3
    keys = batch_keys(redis_url, org, run_id)
    assert [k.split(":")[-2] for k in keys] == ["4"]  # the next batch ran once, then stopped


def test_a_failing_batch_records_the_failure_on_the_run(
    client: Any, org: Org, worker: dict[str, Any], redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    document = ready(org, PLAN)
    worker["provider"] = FakeProvider()
    real = EvaluationExecutor._score
    seen: list[int] = []

    async def score(self: Any, transaction: Any, context: Any, run_id: Any, case: Any,
                    alias: str) -> None:  # fmt: skip
        seen.append(case.position)
        if case.position == 5:
            raise RuntimeError("a bug in the second batch")
        await real(self, transaction, context, run_id, case, alias)

    monkeypatch.setattr(EvaluationExecutor, "_score", score)
    run = wait_run(org, start(org, make_dataset(org, 9, document)))
    assert run["status"] == "failed", run
    assert run["error_code"] == "evaluation_batch_failed"
    assert [r["position"] for r in run["results"]] == [1, 2, 3, 4]
    time.sleep(1)
    assert batch_keys(redis_url, org, run["id"]) == []  # no batch was recorded done or chained
    assert 6 not in seen


def test_a_transient_failure_retries_the_batch_without_rescoring(
    client: Any, org: Org, worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    document = ready(org, PLAN)
    worker["provider"] = provider = FakeProvider()
    real = EvaluationExecutor._score
    failed: list[int] = []

    async def score(self: Any, transaction: Any, context: Any, run_id: Any, case: Any,
                    alias: str) -> None:  # fmt: skip
        if case.position == 5 and not failed:
            failed.append(5)
            raise OperationalError("SELECT 1", {}, Exception("connection lost"))
        await real(self, transaction, context, run_id, case, alias)

    monkeypatch.setattr(EvaluationExecutor, "_score", score)
    run = wait_run(org, start(org, make_dataset(org, 7, document)), timeout=120)
    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 7)
    assert len(provider.calls) == 7  # case 4 (scored before the error) was not asked again


def test_two_runs_interleave_their_batches(
    client: Any, org: Org, other: Org, worker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each batch publishes its successor to the tail of the queue: two tenants' evaluations take
    turns instead of one waiting for the other to finish."""
    document_a, document_b = ready(org, PLAN), ready(other, PLAN)
    order: list[str] = []
    real = EvaluationExecutor.run_batch

    async def run_batch(self: Any, transaction: Any, context: Any, run_id: Any, first: int,
                        size: int) -> Any:  # fmt: skip
        order.append(str(context.tenant_id))
        return await real(self, transaction, context, run_id, first, size)

    worker["provider"] = FakeProvider()
    monkeypatch.setattr(EvaluationExecutor, "run_batch", run_batch)
    run_a = start(org, make_dataset(org, 9, document_a))
    run_b = start(other, make_dataset(other, 9, document_b))
    done_a, done_b = wait_run(org, run_a, timeout=120), wait_run(other, run_b, timeout=120)
    assert done_a["status"] == done_b["status"] == "succeeded"
    assert_each_case_once(done_a, 9)
    assert_each_case_once(done_b, 9)
    a, b = str(org.tenant_id), str(other.tenant_id)
    assert order.count(a) == order.count(b) == 3
    # A's last batch ran after B's first one: the runs took turns
    assert max(i for i, t in enumerate(order) if t == a) > order.index(b)
