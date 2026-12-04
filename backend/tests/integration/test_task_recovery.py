# ruff: noqa: F811 - pytest fixtures imported from the shared agent and RAG API test modules
"""F1: a crashed worker's agent run is recovered through the REAL task/lock path.

Real RabbitMQ, Redis, PostgreSQL (``nexus_app``, forced RLS), Qdrant and the in-process worker
(lease 10 s, see ``test_documents_ingestion.worker_app``). A crashed delivery is reproduced exactly
as a SIGKILL leaves it: the run is claimed (``running``, checkpoint, deadline, ``started``
event) and the dead delivery's idempotency lock is still in Redis, with the TTL the task wrapper
itself gives it and nobody renewing it. Then the same task message is delivered to the worker
again, which is what RabbitMQ does when a consumer dies with the message unacknowledged. Nothing
here calls the runner to "recover": recovery has to happen in the task layer.

Evaluation tasks get the same coverage in ``test_evaluations.py``; the lock layer itself
(simultaneous deliveries, lease renewal, fencing) in ``test_tenant_tasks.py``.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import redis
from celery import Celery

import nexus.tasks.agents as agent_tasks
from nexus.modules.approvals import repository as approval_repo
from nexus.modules.gateway.providers.base import ProviderRequest, ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.tools.servers import parse_servers
from nexus.tasks.agents import RESUME_TASK, RUN_TASK
from nexus.tasks.tenancy import LockBusy, tenant_task_spec
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    events_of,
    held,
    make_agent,
    reply,
    start,
    task_context,
    wait_run,
    worker,
)
from tests.integration.test_documents_ingestion import WORKER_REDIS_DB, worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    PLAN,
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    ready,
    upstream,
)
from tests.integration.test_tools import SERVERS_TOML

WORKER_LEASE_SECONDS = 10  # test_documents_ingestion.worker_app: task_lock_lease_seconds
DELETE = '{"tool": "wiki_delete_page", "arguments": {"page": "Old VPN"}}'
ANSWER = "It moves to the ninth of March [S1]."


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(
        client, with_roles=("owner", "admin", "developer", "member", "approver", "viewer")
    )


@pytest.fixture
def worker_redis(redis_url: str) -> Iterator[redis.Redis]:
    client_ = redis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
    yield client_
    client_.close()


@pytest.fixture
def mcp(client: Any, worker: Any, monkeypatch: pytest.MonkeyPatch) -> FakeMCPServer:
    """The wiki MCP server for the API (registration) and for the worker's runs (calls)."""
    server = FakeMCPServer()
    servers = parse_servers(SERVERS_TOML, source="test", deployed=False, env={})
    app = client.app
    app.state.tools.servers = servers
    app.state.tools.client = httpx.AsyncClient(transport=server.transport())
    app.state.agents.servers = servers
    real = agent_tasks.process_runner

    def runner_with_tools(container: Any) -> Any:
        found = real(container)
        found.servers = servers
        if getattr(found, "_f1_mcp", None) is not server:
            found.client = httpx.AsyncClient(transport=server.transport())
            setattr(found, "_f1_mcp", server)  # noqa: B010 - a test-only marker
        return found

    monkeypatch.setattr(agent_tasks, "process_runner", runner_with_tools)
    return server


class GatedProvider(FakeProvider):
    """Answers like FakeProvider, but each call first waits until the test opens the gate: the
    run is then mid-step, its worker alive and holding (and renewing) the lease."""

    def __init__(self, *steps: ProviderResult) -> None:
        super().__init__(list(steps))
        self.gate = threading.Event()
        self.entered = threading.Event()

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        self.entered.set()
        await asyncio.to_thread(self.gate.wait, 120)
        return await super().complete(request, time_left=time_left)


# ================================================================== helpers


def lock_key(org: Org, task: str, key: str) -> str:
    return f"nexus:tt:{org.tenant_id}:{task}:{key}:lock"


def dead_owner_ttl(task: str) -> int:
    """The TTL a crashed delivery leaves on its lock: what the wrapper sets at acquisition (the
    lease for a leased task; before the F1 fix, the full ``lock_ttl_seconds``)."""
    spec = tenant_task_spec(task)
    assert spec is not None
    return WORKER_LEASE_SECONDS if getattr(spec, "leased", False) else spec.lock_ttl_seconds


def crash_lock(worker_redis: redis.Redis, org: Org, task: str, key: str) -> None:
    """The dead delivery's lock: its token, the TTL the wrapper gave it, nobody renewing it."""
    worker_redis.set(lock_key(org, task, key), "token-of-a-dead-worker", ex=dead_owner_ttl(task))


def claim_like_a_crashed_delivery(client: Any, org: Org, run_id: str) -> None:
    """What the first delivery did before dying: claimed the run, nothing more."""
    from nexus.modules.agents.runner import AgentRunner, RunnerSettings

    app = client.app
    runner_ = AgentRunner(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=True, lexical=True,
                       temperature=None),
    )  # fmt: skip
    db = app.state.agents.db
    ctx = task_context(org)

    async def go() -> Any:
        return await runner_._claim(lambda: db.scoped(ctx), uuid.UUID(run_id))

    assert isinstance(client.portal.call(go), tuple)


def redeliver(worker_app: Celery, org: Org, task: str, key: str, **payload: Any) -> Any:
    """The message as RabbitMQ delivers it again: same task, tenant, key and payload."""
    return worker_app.send_task(
        task, kwargs={"tenant_id": str(org.tenant_id), "idempotency_key": key, **payload}
    )


def kinds(org: Org, run_id: str) -> list[str]:
    return [e["type"] for e in events_of(org, run_id)]


def delete_calls(server: FakeMCPServer) -> int:
    return sum(1 for c in server.calls if c["params"]["name"] == "delete_page")


def delete_agent(org: Org) -> dict[str, Any]:
    tool = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "delete_page"})
    assert tool.status_code == 201, tool.text
    assert tool.json()["requires_approval"] is True
    return make_agent(org, template="tool_loop", config={"tools": [tool.json()["ref"]]})


def pending_approval(org: Org, run_id: str) -> str:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        items = org.get("/v1/approvals", "approver", params={"status": "pending"}).json()["items"]
        found = [a for a in items if a["run_id"] == run_id]
        if found:
            return str(found[0]["id"])
        time.sleep(0.3)
    raise AssertionError("no pending approval")


# ================================================================== 1-2: crash, then redelivery


def test_a_crashed_agent_run_is_recovered_by_its_redelivered_task(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    worker_redis: redis.Redis,
) -> None:  # fmt: skip
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    claim_like_a_crashed_delivery(client, org, run["id"])
    key = f"run:{run['id']}"
    crash_lock(worker_redis, org, RUN_TASK, key)

    started = time.monotonic()
    redeliver(worker_app, org, RUN_TASK, key, run_id=run["id"])
    done = wait_run(org, run["id"], timeout=90)

    assert done["status"] == "succeeded", done
    assert done["output"]["status"] == "answered"
    assert len(provider.calls) == 1  # resumed from the checkpoint, not started over
    assert kinds(org, run["id"]).count("started") == 1  # the same run, not a new one
    assert time.monotonic() - started >= WORKER_LEASE_SECONDS - 2  # waited for the dead lease
    assert time.monotonic() - started < WORKER_LEASE_SECONDS + 30
    assert worker_redis.get(lock_key(org, RUN_TASK, key)) is None


# ================================================================== 3-4: live lock, simultaneity


def test_a_live_workers_lease_is_not_taken_over_by_a_redelivery(
    client: Any, org: Org, worker: Any, worker_app: Celery, worker_redis: redis.Redis,
    redis_url: str,
) -> None:  # fmt: skip
    """A real worker is mid-step for longer than a whole lease. Its lock stays its own (renewed),
    a concurrent delivery through the lock layer is refused, a redelivered message waits, and
    the run completes once, with one model call."""
    import redis.asyncio as aredis

    from nexus.tasks.tenancy import TenantTaskContext, _run_once

    ready(org, PLAN)
    worker.script()
    gated = GatedProvider(reply(ANSWER))
    worker.state["provider"] = gated
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()  # real dispatch
    assert gated.entered.wait(60), "the worker never reached the model call"
    key = f"run:{run['id']}"
    lock = lock_key(org, RUN_TASK, key)
    token = worker_redis.get(lock)
    assert token is not None

    # A second delivery through the framework's lock layer, as another worker would run it.
    spec = tenant_task_spec(RUN_TASK)
    assert spec is not None
    ran: list[bool] = []

    async def body() -> dict[str, Any]:
        ran.append(True)
        return {}

    def second_delivery() -> Any:
        async def go() -> Any:
            r = aredis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
            ctx = TenantTaskContext(org.tenant_id, RUN_TASK, "t", 0, spec.purpose, None)  # type: ignore[arg-type]
            try:
                return await _run_once(spec, ctx, key, r, body, lease_seconds=WORKER_LEASE_SECONDS)
            except LockBusy as exc:
                return exc
            finally:
                await r.aclose()

        return asyncio.run(go())

    refused = second_delivery()
    assert isinstance(refused, LockBusy)
    assert ran == []
    redeliver(worker_app, org, RUN_TASK, key, run_id=run["id"])  # waits behind the holder

    hold_until = time.monotonic() + 1.5 * WORKER_LEASE_SECONDS  # longer than one lease
    while time.monotonic() < hold_until:
        assert worker_redis.get(lock) == token  # same owner: renewed, never taken over
        assert int(worker_redis.pttl(lock)) > 0  # type: ignore[arg-type]
        time.sleep(0.5)
    assert org.get(f"/v1/agent-runs/{run['id']}", "member").json()["status"] == "running"
    gated.gate.set()

    done = wait_run(org, run["id"], timeout=90)
    assert done["status"] == "succeeded", done
    assert len(gated.calls) == 1
    assert kinds(org, run["id"]).count("started") == 1
    time.sleep(2)  # let the queued redelivery be consumed: it replays, it does not re-run
    assert len(gated.calls) == 1
    assert kinds(org, run["id"]).count("finished") == 1


def test_two_simultaneous_redeliveries_resume_the_run_once(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    worker_redis: redis.Redis,
) -> None:  # fmt: skip
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    claim_like_a_crashed_delivery(client, org, run["id"])
    key = f"run:{run['id']}"
    crash_lock(worker_redis, org, RUN_TASK, key)
    first = redeliver(worker_app, org, RUN_TASK, key, run_id=run["id"])
    second = redeliver(worker_app, org, RUN_TASK, key, run_id=run["id"])

    done = wait_run(org, run["id"], timeout=90)
    assert done["status"] == "succeeded", done
    assert first.get(timeout=90) == second.get(timeout=90)  # one ran, the other replayed
    assert len(provider.calls) == 1
    events = kinds(org, run["id"])
    assert events.count("started") == 1
    assert events.count("answered") == 1
    assert events.count("finished") == 1


# ================================================================== 5: approvals


def test_an_approved_call_runs_exactly_once_even_when_its_resume_is_delivered_again(
    client: Any, org: Org, worker: Any, mcp: FakeMCPServer, worker_app: Celery,
) -> None:  # fmt: skip
    worker.script(reply(DELETE), reply('{"final": "INSUFFICIENT_EVIDENCE"}'))
    agent = delete_agent(org)
    run = start(org, agent["id"], "Remove the old VPN page").json()
    approval = pending_approval(org, run["id"])
    assert org.get(f"/v1/agent-runs/{run['id']}", "member").json()["status"] == "awaiting_approval"
    assert delete_calls(mcp) == 0

    decided = org.post(f"/v1/approvals/{approval}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text
    done = wait_run(org, run["id"], timeout=90)
    assert done["status"] == "succeeded", done
    assert delete_calls(mcp) == 1

    # RabbitMQ delivers the resume once more (e.g. the ack was lost): nothing runs again.
    again = redeliver(worker_app, org, RESUME_TASK, f"resume:{approval}", run_id=run["id"])
    again.get(timeout=60)
    assert delete_calls(mcp) == 1
    assert kinds(org, run["id"]).count("finished") == 1


def test_a_crash_during_an_approved_call_never_sends_it_twice(
    client: Any, org: Org, worker: Any, mcp: FakeMCPServer, worker_app: Celery,
    worker_redis: redis.Redis,
) -> None:  # fmt: skip
    """The resume delivery marked the approved call executed (always done BEFORE sending it),
    then died. Its redelivery recovers the lock and the run, and does not send the call again.
    Milestone 2.2: nobody knows whether the call ran, so the outcome is recorded as unknown (not
    as a refusal); tests/integration/test_tool_outcomes.py covers every crash point."""
    worker.script(reply(DELETE), reply('{"final": "INSUFFICIENT_EVIDENCE"}'))
    agent = delete_agent(org)
    run = start(org, agent["id"], "Remove the old VPN page").json()
    approval = pending_approval(org, run["id"])
    published: list[Any] = []

    async def hold(*args: Any) -> None:  # the resume message is "in flight"; the test sends it
        published.append(args)

    client.app.state.approvals._resume = hold
    decided = org.post(f"/v1/approvals/{approval}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text
    assert org.get(f"/v1/agent-runs/{run['id']}", "member").json()["status"] == "running"

    async def mark_executed() -> None:  # exactly what _decided_call does before the MCP call
        async with client.app.state.agents.db.scoped(task_context(org)) as session:
            await approval_repo.clear_arguments(session, uuid.UUID(approval), executed=True)

    client.portal.call(mark_executed)
    key = f"resume:{approval}"
    crash_lock(worker_redis, org, RESUME_TASK, key)
    redeliver(worker_app, org, RESUME_TASK, key, run_id=run["id"])

    done = wait_run(org, run["id"], timeout=90)
    assert done["status"] == "succeeded", done
    assert delete_calls(mcp) == 0  # the side effect is never repeated by the recovery
    events = events_of(org, run["id"])
    assert [e["type"] for e in events if e["type"] == "tool_refused"] == []
    unknown = [e["payload"] for e in events if e["type"] == "tool_outcome_unknown"]
    assert unknown == [
        {"tool": "wiki_delete_page", "reason": "outcome_not_recorded", "approval_id": approval}
    ]  # the event names its approval (Milestone 4)


# ================================================================== 6-7: cancel, deadline


def test_a_run_cancelled_while_its_worker_is_dead_ends_cancelled_on_recovery(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    worker_redis: redis.Redis,
) -> None:  # fmt: skip
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    claim_like_a_crashed_delivery(client, org, run["id"])
    key = f"run:{run['id']}"
    crash_lock(worker_redis, org, RUN_TASK, key)
    # The heartbeat is fresh (the worker died moments ago): the cancel is a request, honoured by
    # whichever delivery runs the run next.
    cancelled = org.post(f"/v1/agent-runs/{run['id']}/cancel", "member")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "running"
    assert cancelled.json()["cancel_requested"] is True

    redeliver(worker_app, org, RUN_TASK, key, run_id=run["id"])
    done = wait_run(org, run["id"], timeout=90)
    assert done["status"] == "cancelled", done
    assert provider.calls == []  # no further step ran
    assert kinds(org, run["id"]).count("finished") == 1


def test_a_run_whose_deadline_passed_during_the_crash_times_out_on_recovery(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    worker_redis: redis.Redis,
) -> None:  # fmt: skip
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    agent = make_agent(org, config={"timeout_seconds": 10})  # the minimum
    run = start(org, agent["id"], "When does the launch move?").json()
    claim_like_a_crashed_delivery(client, org, run["id"])  # deadline = now + 10 s
    key = f"run:{run['id']}"
    crash_lock(worker_redis, org, RUN_TASK, key)  # the lease lapses after the deadline
    redeliver(worker_app, org, RUN_TASK, key, run_id=run["id"])

    done = wait_run(org, run["id"], timeout=90)
    assert done["status"] == "timed_out", done
    assert done["error_code"] == "deadline"
    assert provider.calls == []
    assert kinds(org, run["id"]).count("finished") == 1
