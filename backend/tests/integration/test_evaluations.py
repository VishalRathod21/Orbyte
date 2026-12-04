# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Evaluations end to end (migration 0026, ADR-0047).

Real PostgreSQL, RabbitMQ, Redis, Qdrant and the in-process worker; deterministic fake
embeddings; the offline ``fake`` model provider. The end-to-end test publishes through the API
and lets the worker run ``nexus.tenant.evals.run`` under ``task.evaluation``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import pytest

import nexus.tasks.documents as document_tasks
import nexus.tasks.evaluations as eval_tasks
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext
from nexus.modules.agents.runner import RunnerSettings
from nexus.modules.evaluations.executor import EvaluationExecutor
from nexus.modules.gateway.providers.base import ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.service import build_gateway_service
from nexus.tasks.base import worker_container as base_worker_container
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import app_connection, set_ctx, superuser
from tests.integration.mgmt_support import Org, key_headers, new_org
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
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


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "developer", "member", "viewer"))


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner",))


def reply(text: str) -> ProviderResult:
    return ProviderResult(text, "stop", 60, 9, provider_request_id="fake-eval")


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    routes = tmp_path / "eval-models.toml"
    routes.write_text(MODELS_TOML, encoding="utf-8")
    state: dict[str, Any] = {"provider": FakeProvider(), "container": None, "containers": {}}

    class _Container:
        def __init__(self, real: Any, settings: Any) -> None:
            self._real = real
            self.settings = settings

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    async def container() -> Any:
        # One per event loop, like the real worker_container (see test_agents.worker).
        loop = id(asyncio.get_running_loop())
        if state["containers"].get(loop) is None:
            real = await base_worker_container()
            settings = real.settings.model_copy(update={
                "llm_models_file": routes, "llm_groq_api_key": None, "rag_model_alias": "echo",
            })  # fmt: skip
            state["containers"][loop] = _Container(real, settings)
        state["container"] = state["containers"][loop]
        return state["container"]

    def gateway(settings: Any, db: Any, redis: Any = None) -> Any:
        service = build_gateway_service(settings, db, redis)
        service.providers["fake"] = state["provider"]
        return service

    monkeypatch.setattr(eval_tasks, "worker_container", container)
    monkeypatch.setattr(document_tasks, "build_gateway_service", gateway)
    monkeypatch.setattr(document_tasks, "_gateways", {})
    monkeypatch.setattr(eval_tasks, "_executors", {})
    return state


@pytest.fixture
def held(client: Any) -> list[uuid.UUID]:
    published: list[uuid.UUID] = []

    async def dispatch(_: Any, run_id: uuid.UUID) -> None:
        published.append(run_id)

    client.app.state.evaluations._dispatch = dispatch
    return published


def dataset(org: Org, document: str | None = None, **over: Any) -> dict[str, Any]:
    cases = [
        {"question": "When does the launch move?", "must_include": ["ninth of March"],
         **({"expected_documents": [document]} if document else {})},
        {"question": "What colour is the CEO's car?", "expect_decline": True},
        {"question": "How did revenue develop?", "must_not_include": ["fell"]},
    ]  # fmt: skip
    body = {"name": f"set-{uuid.uuid4().hex[:6]}", "cases": cases, **over}
    resp = org.post("/v1/evals/datasets", "developer", json=body)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def wait_run(org: Org, run_id: str, timeout: float = 90) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body: dict[str, Any] = org.get(f"/v1/evals/runs/{run_id}", "member").json()
        if body["status"] in ("succeeded", "failed", "cancelled"):
            return body
        time.sleep(0.3)
    raise AssertionError("evaluation did not finish")


# ================================================================== end to end


async def test_an_evaluation_runs_through_the_worker_and_scores_each_case(
    org: Org, worker: dict[str, Any], migrated_postgres: PostgresInfo
) -> None:
    document = ready(org, PLAN)
    worker["provider"] = FakeProvider([
        reply("The launch moves to the ninth of March [S1]."),
        reply("INSUFFICIENT_EVIDENCE"),
        reply("Revenue fell in the south [S1]."),
    ])  # fmt: skip
    data = dataset(org, document)
    detail = org.get(f"/v1/evals/datasets/{data['id']}", "member").json()
    assert [c["position"] for c in detail["cases"]] == [1, 2, 3]
    resp = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={})
    assert resp.status_code == 202, resp.text
    run = wait_run(org, resp.json()["id"])
    assert run["status"] == "succeeded", run
    results = run["results"]
    assert [r["passed"] for r in results] == [True, True, False]
    assert results[0]["retrieval_hit"] is True
    assert results[0]["retrieved_documents"][0] == document
    assert results[2]["failures"] == ["forbidden_phrase"]
    assert run["summary"]["cases"] == 3
    assert run["summary"]["passed"] == 2
    assert run["summary"]["retrieval_hit_rate"] == 1.0
    async with superuser(migrated_postgres) as su:
        usage = await su.fetch(
            "SELECT actor_type, purpose, user_id FROM llm_usage_events WHERE tenant_id = $1",
            org.tenant_id,
        )
    assert {(r["actor_type"], r["purpose"], r["user_id"]) for r in usage} == {
        ("task", "task.evaluation", None)
    }


# ================================================================== API rules


def test_permissions_and_isolation(org: Org, other: Org, held: list[uuid.UUID]) -> None:
    body = {"name": "x", "cases": [{"question": "q?"}]}
    assert org.post("/v1/evals/datasets", "member", json=body).status_code == 403
    data = dataset(org)
    assert org.get("/v1/evals/datasets", "viewer").status_code == 403  # evals:read needed
    assert org.get(f"/v1/evals/datasets/{data['id']}", "member").status_code == 200
    assert org.post(f"/v1/evals/datasets/{data['id']}/runs", "member", json={}).status_code == 403
    assert other.get(f"/v1/evals/datasets/{data['id']}", "owner").status_code == 404
    key = key_headers(org.api_key("developer", name="bot")["secret"])
    assert org.get("/v1/evals/datasets", key).status_code == 403


def test_validation_and_unique_names(org: Org) -> None:
    for bad in (
        {"name": "x", "cases": []},
        {"name": "x", "cases": [{"question": ""}]},
        {"name": "x", "cases": [{"question": "q", "must_include": [""]}]},
        {"name": "x", "cases": [{"question": "q", "surprise": 1}]},
    ):
        assert org.post("/v1/evals/datasets", "developer", json=bad).status_code == 422, bad
    dataset(org, name="Launch checks")
    dup = org.post("/v1/evals/datasets", "developer",
                   json={"name": "Launch checks", "cases": [{"question": "q?"}]})  # fmt: skip
    assert (dup.status_code, dup.json()["code"]) == (409, "eval_dataset_name_taken")


def test_one_active_run_and_local_models_only(org: Org, held: list[uuid.UUID]) -> None:
    data = dataset(org)
    for model in ("fast", "quality", "missing"):
        resp = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={"model": model})
        assert (resp.status_code, resp.json()["code"]) == (409, "eval_model_unavailable"), model
    first = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={}).json()
    assert first["model"] == "echo"
    second = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={})
    assert (second.status_code, second.json()["code"]) == (409, "eval_run_active")
    cancelled = org.post(f"/v1/evals/runs/{first['id']}/cancel", "developer").json()
    assert cancelled["status"] == "cancelled"
    assert (
        org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={}).status_code == 202
    )
    assert len(held) == 2


def test_a_run_resumes_and_stops_when_cancelled(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    ready(org, PLAN)
    data = dataset(org)
    run = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={}).json()
    app = client.app

    class CancelAfterFirst(FakeProvider):
        async def complete(self, request: Any, *, time_left: float) -> ProviderResult:
            result = await super().complete(request, time_left=time_left)
            async with app.state.evaluations.db.scoped(
                TenantContext(org.tenant_id, user_id=org.accounts["developer"].user_id)
            ) as session:
                from nexus.modules.evaluations import repository as eval_repo

                await eval_repo.set_status(session, uuid.UUID(run["id"]), "cancelled")
            return result

    app.state.gateway.providers["fake"] = CancelAfterFirst([reply("ninth of March [S1].")] * 3)
    executor = EvaluationExecutor(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=False, lexical=False,
                       temperature=None),
    )  # fmt: skip
    ctx = TenantContext(
        org.tenant_id, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_EVALUATION
    )
    db = app.state.evaluations.db

    async def go() -> Any:
        return await executor.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run["id"]))

    assert client.portal.call(go) == {"status": "cancelled"}
    body = org.get(f"/v1/evals/runs/{run['id']}", "member").json()
    assert body["status"] == "cancelled"
    assert len(body["results"]) == 1  # the first case was scored, then the run stopped


# ================================================================== database guarantees


async def test_datasets_cases_and_results_are_immutable(
    client: Any, org: Org, held: list[uuid.UUID], migrated_postgres: PostgresInfo
) -> None:
    data = dataset(org)
    run = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={}).json()
    user = org.accounts["developer"].user_id
    for sql, args in (
        ("UPDATE eval_datasets SET name = 'x' WHERE id = $1", (uuid.UUID(data["id"]),)),
        ("UPDATE eval_cases SET question = 'x' WHERE dataset_id = $1", (uuid.UUID(data["id"]),)),
        ("DELETE FROM eval_runs WHERE id = $1", (uuid.UUID(run["id"]),)),
        ("UPDATE eval_runs SET status = 'succeeded' WHERE id = $1", (uuid.UUID(run["id"]),)),
        ("UPDATE eval_runs SET model_alias = 'other' WHERE id = $1", (uuid.UUID(run["id"]),)),
    ):
        with pytest.raises(asyncpg.PostgresError):
            await _exec(migrated_postgres, org.tenant_id, user, sql, *args)


async def _exec(pg: PostgresInfo, tenant: uuid.UUID, user: uuid.UUID, sql: str, *args: Any) -> None:
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, tenant, user)
        await conn.execute(sql, *args)


# ================================================================== F1: crash recovery (real task)
#
# As in test_task_recovery: the crashed delivery's state (run ``running``, the cases it scored,
# its lock with the TTL the wrapper gave it and nobody renewing it) is recreated exactly, then the
# message is delivered to the in-process worker again (lease 10 s in its settings).

F1_LEASE = 10


def _eval_context(org: Org) -> TenantContext:
    return TenantContext(
        org.tenant_id, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_EVALUATION
    )


def _crashed_after_first_case(client: Any, org: Org, data: dict[str, Any]) -> dict[str, Any]:
    """A queued run (dispatch held), then what its dead delivery did: ``running``, case 1 scored."""
    from nexus.modules.evaluations import repository as eval_repo

    run = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={})
    assert run.status_code == 202, run.text
    run_id = uuid.UUID(run.json()["id"])
    first_case = uuid.UUID(org.get(f"/v1/evals/datasets/{data['id']}", "member").json()
                           ["cases"][0]["id"])  # fmt: skip

    async def crashed() -> None:
        async with client.app.state.evaluations.db.scoped(_eval_context(org)) as session:
            await eval_repo.set_status(session, run_id, "running")
            await eval_repo.insert_result(
                session, run_id, first_case, answer_status="answered",
                answer="The launch moves to the ninth of March [S1].", retrieved=[],
                retrieval_hit=None, passed=True, failures=[], latency_ms=4242,
            )  # fmt: skip

    client.portal.call(crashed)
    return run.json()  # type: ignore[no-any-return]


def _eval_lock(redis_url: str, org: Org, run_id: str, ttl: int) -> Any:
    import redis as sync_redis

    from tests.integration.test_documents_ingestion import WORKER_REDIS_DB

    client_ = sync_redis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
    key = f"nexus:tt:{org.tenant_id}:{eval_tasks.EVAL_TASK}:eval:{run_id}:lock"
    client_.set(key, "token-of-a-dead-worker", ex=ttl)
    return client_, key


def _dead_owner_ttl() -> int:
    from nexus.tasks.tenancy import tenant_task_spec

    spec = tenant_task_spec(eval_tasks.EVAL_TASK)
    assert spec is not None
    return F1_LEASE if getattr(spec, "leased", False) else spec.lock_ttl_seconds


def _redeliver_eval(worker_app: Any, org: Org, run_id: str) -> Any:
    return worker_app.send_task(eval_tasks.EVAL_TASK, kwargs={
        "tenant_id": str(org.tenant_id), "idempotency_key": f"eval:{run_id}", "run_id": run_id,
    })  # fmt: skip


def test_a_crashed_evaluation_is_continued_once_by_its_redelivered_tasks(
    client: Any, org: Org, worker: dict[str, Any], held: list[uuid.UUID], worker_app: Any,
    redis_url: str,
) -> None:  # fmt: skip
    document = ready(org, PLAN)
    provider = FakeProvider([reply("INSUFFICIENT_EVIDENCE"), reply("Revenue grew [S1].")])
    worker["provider"] = provider
    data = dataset(org, document)
    run = _crashed_after_first_case(client, org, data)
    # The TTL the wrapper gives the lock (its lease; before F1, the full 2 h), never renewed.
    lock_client, key = _eval_lock(redis_url, org, run["id"], _dead_owner_ttl())
    try:
        started = time.monotonic()
        first = _redeliver_eval(worker_app, org, run["id"])
        second = _redeliver_eval(worker_app, org, run["id"])  # two deliveries at once
        done = wait_run(org, run["id"], timeout=120)
        assert done["status"] == "succeeded", done
        assert first.get(timeout=60) == second.get(timeout=60)  # one ran, the other replayed
        assert time.monotonic() - started >= F1_LEASE - 2  # waited for the dead lease
        results = sorted(done["results"], key=lambda r: r["position"])
        assert [r["position"] for r in results] == [1, 2, 3]  # each case exactly once
        assert results[0]["latency_ms"] == 4242  # the crashed delivery's case was kept
        assert len(provider.calls) == 2  # only the two unscored cases were asked
        assert done["summary"]["cases"] == 3
        assert lock_client.get(key) is None
    finally:
        lock_client.close()


def test_an_evaluation_behind_a_long_fixed_ttl_lock_waits_instead_of_failing(
    client: Any, org: Org, worker: dict[str, Any], held: list[uuid.UUID], worker_app: Any,
    redis_url: str,
) -> None:  # fmt: skip
    """A lock with the old fixed 2 h TTL (left by a worker from before the fix, during an
    upgrade): the redelivery keeps polling (every lease + 1 s at most) instead of giving up after
    ~14 s, and continues the run as soon as the lock is gone."""
    document = ready(org, PLAN)
    worker["provider"] = FakeProvider([reply("INSUFFICIENT_EVIDENCE"), reply("Revenue grew.")])
    data = dataset(org, document)
    run = _crashed_after_first_case(client, org, data)
    lock_client, key = _eval_lock(redis_url, org, run["id"], eval_tasks.EVAL_LOCK_SECONDS)
    try:
        sent = _redeliver_eval(worker_app, org, run["id"])
        time.sleep(25)  # past the old ~14 s give-up point, and past two lease-capped waits
        assert sent.state != "FAILURE"
        mid = org.get(f"/v1/evals/runs/{run['id']}", "member").json()
        assert mid["status"] == "running"
        assert len(mid["results"]) == 1  # nothing ran beside the holder
        lock_client.delete(key)  # the lock expires
        done = wait_run(org, run["id"], timeout=90)
        assert done["status"] == "succeeded", done
        assert len(done["results"]) == 3
    finally:
        lock_client.close()


def test_an_evaluation_cancelled_while_its_worker_is_dead_stays_cancelled(
    client: Any, org: Org, worker: dict[str, Any], held: list[uuid.UUID], worker_app: Any,
    redis_url: str,
) -> None:  # fmt: skip
    document = ready(org, PLAN)
    provider = FakeProvider([reply("INSUFFICIENT_EVIDENCE"), reply("Revenue grew.")])
    worker["provider"] = provider
    data = dataset(org, document)
    run = _crashed_after_first_case(client, org, data)
    lock_client, _ = _eval_lock(redis_url, org, run["id"], F1_LEASE)
    try:
        cancelled = org.post(f"/v1/evals/runs/{run['id']}/cancel", "developer")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        _redeliver_eval(worker_app, org, run["id"]).get(timeout=60)
        after = org.get(f"/v1/evals/runs/{run['id']}", "member").json()
        assert after["status"] == "cancelled"
        assert len(after["results"]) == 1
        assert provider.calls == []
    finally:
        lock_client.close()
