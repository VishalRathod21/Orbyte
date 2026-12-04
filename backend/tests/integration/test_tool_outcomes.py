# ruff: noqa: F811 - pytest fixtures imported from the shared agent and RAG API test modules
"""Milestone 2.2: the outcome of an approved tool call survives a crash, and is never invented.

An approved call is claimed (``approval_requests.executed``) before it is sent; its outcome
(``succeeded`` / ``failed`` / ``refused`` / ``unknown``) and the result the model is shown are
recorded on the approval together with the run event, in one transaction.

**Crash injection.** The first delivery runs in-process and is killed at an exact point by an
exception that is not an ``Exception`` (``_Crash``): no handler catches it, the open transaction
rolls back, nothing more is written, as when the process is SIGKILLed. The dead delivery's lock is
left in Redis (``crash_lock``) and the SAME task message is delivered again through the real
broker to the real in-process worker (RabbitMQ, Redis, PostgreSQL with ``nexus_app`` and forced
RLS): the resume task (the agent-resume-worker's queue) or the run task (the agent-worker's).

**Exactly once.** ``FakeMCPServer.executions`` counts the side effects the server really performed;
a replay of an idempotent call (same key) is not one.

Crash points: before the call is sent, while it is in flight (the server acted, the answer never
arrived), after the answer but before the outcome is recorded, after the outcome is recorded but
before the checkpoint, and before the run finishes.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
import redis
from celery import Celery

import nexus.tasks.agents as agent_tasks
from nexus.modules.agents import repository as agents_repo
from nexus.modules.agents import runner as runner_module
from nexus.modules.approvals import repository as approval_repo
from nexus.modules.audit.service import AuditService
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.tools import registry as tool_registry
from nexus.modules.tools.servers import parse_servers
from nexus.tasks.agents import RESUME_TASK, RUN_TASK
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    events_of,
    held,
    task_context,
    wait_run,
    worker,
)
from tests.integration.test_approvals import FINAL, execute, paused_run, reply
from tests.integration.test_approvals import runner as approvals_runner
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    upstream,
)
from tests.integration.test_task_recovery import (  # noqa: F401 - shared fixtures and helpers
    crash_lock,
    org,
    redeliver,
    worker_redis,
)
from tests.integration.test_tools import SERVERS_TOML

PLAIN = "plain"
IDEMPOTENT = "idempotent"
DELETED = "Deleted the page 'Old VPN' (receipt 7731)."


class _Crash(BaseException):
    """The worker process dies here: nothing catches it, nothing more is written."""


def _servers_toml(idempotent: bool) -> dict[str, Any]:
    servers = [dict(s) for s in SERVERS_TOML["servers"]]
    if idempotent:
        servers[0]["idempotent_tools"] = ["delete_page"]
    return {"servers": servers}


@pytest.fixture
def resume_held(client: Any) -> list[Any]:
    """Approving publishes nothing: the test delivers the resume itself."""
    published: list[Any] = []

    async def hold(*args: Any) -> None:
        published.append(args)

    client.app.state.approvals._resume = hold
    return published


@pytest.fixture
def tools(
    client: Any, worker: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], FakeMCPServer]:
    """``tools(mode)``: one wiki MCP server for the API, the in-process first delivery and the
    worker's redelivery; in ``idempotent`` mode the operator declares delete_page idempotent and
    the server deduplicates by key."""

    def install(mode: str) -> FakeMCPServer:
        idempotent = mode == IDEMPOTENT
        server = FakeMCPServer(idempotent=idempotent)
        server.handlers["delete_page"] = lambda _args: (DELETED, False)
        servers = parse_servers(_servers_toml(idempotent), source="test", deployed=False, env={})
        app = client.app
        app.state.tools.servers = servers
        app.state.tools.client = httpx.AsyncClient(transport=server.transport())
        app.state.agents.servers = servers
        real = agent_tasks.process_runner

        def runner_with_tools(container: Any) -> Any:
            found = real(container)
            found.servers = servers
            found.client = httpx.AsyncClient(transport=server.transport())
            return found

        monkeypatch.setattr(agent_tasks, "process_runner", runner_with_tools)
        return server

    return install


# ================================================================== helpers


def runner(client: Any, server: FakeMCPServer, provider: FakeProvider) -> Any:
    """An in-process executor wired like the worker's (with the audit service)."""
    found = approvals_runner(client, server, provider)
    found.audit = AuditService(client.app.state.agents.db)
    return found


def _approved(client: Any, org: Org, server: FakeMCPServer) -> tuple[str, str]:
    """A delete_page run paused at its approval, then approved (the resume is held)."""
    run_id, approval_id = paused_run(client, org, server)
    decided = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "running"
    return run_id, approval_id


@contextmanager
def _crash_at(point: str, server: FakeMCPServer, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patch:
        if point == "before_send":

            async def call(*_args: Any, **_kwargs: Any) -> Any:
                raise _Crash("before the call is sent (after the claim)")

            patch.setattr(tool_registry, "call", call)
        elif point == "in_flight":

            def in_flight(_tool: str) -> None:
                server.in_flight = None  # once
                raise _Crash("the server acted; the worker died before the answer arrived")

            server.in_flight = in_flight
        elif point == "before_record":
            real_record = approval_repo.record_outcome

            async def record(*args: Any, **kwargs: Any) -> Any:
                if args[2] in ("succeeded", "failed"):
                    raise _Crash("the answer arrived; the outcome was not recorded")
                return await real_record(*args, **kwargs)

            patch.setattr(approval_repo, "record_outcome", record)
        elif point == "before_checkpoint":

            async def save(*_args: Any, **_kwargs: Any) -> Any:
                raise _Crash("the outcome is recorded; the checkpoint after the step is not")

            patch.setattr(agents_repo, "save_checkpoint", save)
        elif point == "before_finish":

            async def finish(*_args: Any, **_kwargs: Any) -> Any:
                raise _Crash("everything is checkpointed; the run did not finish")

            patch.setattr(runner_module.AgentRunner, "_finish", finish)
        else:  # pragma: no cover
            raise AssertionError(point)
        yield
    server.in_flight = None


def _first_delivery_dies(
    client: Any, org: Org, server: FakeMCPServer, run_id: str, point: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    agent_runner = runner(client, server, FakeProvider([reply(FINAL)]))
    db = client.app.state.agents.db
    ctx = task_context(org)

    async def go() -> str:
        try:
            await agent_runner.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id))
        except _Crash:  # caught only here, outside the runner: every transaction rolled back
            return "crashed"
        return "survived"

    with _crash_at(point, server, monkeypatch):
        assert client.portal.call(go) == "crashed"


def _redeliver(
    worker_app: Celery, worker_redis: redis.Redis, worker: Any, org: Org, run_id: str,
    approval_id: str, task: str,
) -> tuple[dict[str, Any], FakeProvider]:  # fmt: skip
    provider = worker.script(reply(FINAL))
    key = f"resume:{approval_id}" if task == RESUME_TASK else f"run:{run_id}"
    crash_lock(worker_redis, org, task, key)  # the dead delivery's lock, unrenewed
    redeliver(worker_app, org, task, key, run_id=run_id)
    return wait_run(org, run_id, timeout=120), provider


def _approval(client: Any, org: Org, approval_id: str) -> Any:
    db = client.app.state.agents.db

    async def go() -> Any:
        async with db.scoped(task_context(org)) as session:
            return await approval_repo.lock(session, uuid.UUID(approval_id))

    return client.portal.call(go)


def _types(org: Org, run_id: str) -> list[str]:
    return [e["type"] for e in events_of(org, run_id)]


def _unknown_audits(org: Org, approval_id: str) -> list[dict[str, Any]]:
    resp = org.get("/v1/audit-log", "owner", params={"action": "agent.tool_outcome_unknown"})
    assert resp.status_code == 200, resp.text
    return [e for e in resp.json()["items"] if e.get("resource_id") == approval_id]


def _told(provider: FakeProvider) -> str:
    return provider.calls[-1].messages[-1].content


# ================================================================== crash points x tools


EXPECTED = {
    # point: (executions after the redelivery, plain outcome, idempotent outcome)
    "before_send": (0, "unknown", "succeeded"),
    "in_flight": (1, "unknown", "succeeded"),
    "before_record": (1, "unknown", "succeeded"),
}


@pytest.mark.parametrize("task", [RESUME_TASK, RUN_TASK], ids=["resume-worker", "agent-worker"])
@pytest.mark.parametrize("mode", [PLAIN, IDEMPOTENT])
@pytest.mark.parametrize("point", list(EXPECTED))
def test_a_crash_between_the_claim_and_the_record_never_invents_an_outcome(
    client: Any, org: Org, tools: Callable[[str], FakeMCPServer], resume_held: list[Any],
    held: list[uuid.UUID],
    worker: Any, worker_app: Celery, worker_redis: redis.Redis, monkeypatch: pytest.MonkeyPatch,
    point: str, mode: str, task: str,
) -> None:  # fmt: skip
    server = tools(mode)
    run_id, approval_id = _approved(client, org, server)
    _first_delivery_dies(client, org, server, run_id, point, monkeypatch)
    claimed = _approval(client, org, approval_id)
    assert claimed.executed
    assert claimed.outcome is None
    executed_before = len(server.executions)

    done, provider = _redeliver(worker_app, worker_redis, worker, org, run_id, approval_id, task)

    assert done["status"] == "succeeded", done
    executions, plain, idem = EXPECTED[point]
    record = _approval(client, org, approval_id)
    types = _types(org, run_id)
    assert "tool_refused" not in types  # an ambiguous call is never reported as refused
    assert types.count("finished") == 1
    assert types[-1] == "finished"
    if mode == PLAIN:
        # Never sent again; the outcome is recorded as unknown, audited, and told to the model.
        assert len(server.executions) == executed_before == executions
        assert record.outcome == plain == "unknown"
        unknown = [e for e in events_of(org, run_id) if e["type"] == "tool_outcome_unknown"]
        assert [e["payload"] for e in unknown] == [
            {
                "tool": "wiki_delete_page",
                "reason": "outcome_not_recorded",
                "approval_id": approval_id,
            }
        ]
        assert "tool_result" not in types
        assert len(_unknown_audits(org, approval_id)) == 1
        assert "outcome of this call is unknown" in _told(provider)
    else:
        # Reconciled: the same call with the same key; the server performed it at most once.
        assert len(server.executions) == 1
        assert {e["key"] for e in server.executions} == {f"approval:{approval_id}"}
        assert len(server.replays) == executions  # answered from the first call when it ran
        assert record.outcome == idem == "succeeded"
        results = [e for e in events_of(org, run_id) if e["type"] == "tool_result"]
        assert len(results) == 1
        assert results[0]["payload"]["reconciled"] is True
        assert "tool_outcome_unknown" not in types
        assert DELETED in _told(provider)  # the run continued with the real result
    assert record.outcome_result is None  # cleared when the run finished


@pytest.mark.parametrize("task", [RESUME_TASK, RUN_TASK], ids=["resume-worker", "agent-worker"])
@pytest.mark.parametrize("mode", [PLAIN, IDEMPOTENT])
@pytest.mark.parametrize("point", ["before_checkpoint", "before_finish"])
def test_a_crash_after_the_record_continues_with_the_recorded_result(
    client: Any, org: Org, tools: Callable[[str], FakeMCPServer], resume_held: list[Any],
    held: list[uuid.UUID],
    worker: Any, worker_app: Celery, worker_redis: redis.Redis, monkeypatch: pytest.MonkeyPatch,
    point: str, mode: str, task: str,
) -> None:  # fmt: skip
    server = tools(mode)
    run_id, approval_id = _approved(client, org, server)
    _first_delivery_dies(client, org, server, run_id, point, monkeypatch)
    recorded = _approval(client, org, approval_id)
    assert recorded.outcome == "succeeded"
    assert recorded.outcome_result == DELETED

    done, provider = _redeliver(worker_app, worker_redis, worker, org, run_id, approval_id, task)

    assert done["status"] == "succeeded", done
    assert len(server.executions) == 1  # never sent again
    assert server.replays == []
    types = _types(org, run_id)
    assert types.count("tool_result") == 1  # recorded once, with the outcome
    assert "tool_refused" not in types
    assert "tool_outcome_unknown" not in types
    if point == "before_checkpoint":  # the step ran again and used the recorded result
        assert DELETED in _told(provider)
    final = _approval(client, org, approval_id)
    assert final.outcome == "succeeded"
    assert final.outcome_result is None  # cleared when the run finished


# ================================================================== duplicates


@pytest.mark.parametrize("mode", [PLAIN, IDEMPOTENT])
def test_two_executors_recovering_the_same_call_record_one_outcome(
    client: Any, org: Org, tools: Callable[[str], FakeMCPServer], resume_held: list[Any],
    held: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:  # fmt: skip
    """Duplicate delivery after a crash in flight: two executors recover at once (the overlap a
    frozen worker opens; the task lock normally serializes them)."""
    server = tools(mode)
    run_id, approval_id = _approved(client, org, server)
    _first_delivery_dies(client, org, server, run_id, "in_flight", monkeypatch)
    db = client.app.state.agents.db
    ctx = task_context(org)
    first = runner(client, server, FakeProvider([reply(FINAL), reply(FINAL)]))
    second = runner(client, server, FakeProvider([reply(FINAL), reply(FINAL)]))

    async def both() -> list[Any]:
        return list(await asyncio.gather(
            first.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id)),
            second.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id)),
            return_exceptions=True,
        ))  # fmt: skip

    outcomes = client.portal.call(both)
    assert sorted(str(o.get("status")) for o in outcomes) in (
        ["skipped", "succeeded"], ["succeeded", "succeeded"]), outcomes  # fmt: skip
    assert len(server.executions) == 1, outcomes  # the in-flight one; never repeated
    types = _types(org, run_id)
    assert types.count("finished") == 1
    assert types[-1] == "finished"
    record = _approval(client, org, approval_id)
    if mode == PLAIN:
        assert record.outcome == "unknown"
        assert types.count("tool_outcome_unknown") == 1  # one record, one event
        assert len(_unknown_audits(org, approval_id)) == 1
    else:
        assert record.outcome == "succeeded"
        assert types.count("tool_result") <= 1
        assert "tool_outcome_unknown" not in types


def test_a_redelivered_resume_after_the_run_finished_sends_nothing(
    client: Any, org: Org, tools: Callable[[str], FakeMCPServer], resume_held: list[Any],
    held: list[uuid.UUID],
    worker: Any, worker_app: Celery, worker_redis: redis.Redis, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    server = tools(PLAIN)
    run_id, approval_id = _approved(client, org, server)
    _first_delivery_dies(client, org, server, run_id, "before_finish", monkeypatch)
    _redeliver(worker_app, worker_redis, worker, org, run_id, approval_id, RESUME_TASK)
    again = redeliver(worker_app, org, RESUME_TASK, f"resume:{approval_id}", run_id=run_id)
    again.get(timeout=60)
    assert len(server.executions) == 1
    assert _types(org, run_id).count("finished") == 1


# ================================================================== without a crash


@pytest.mark.parametrize(
    ("setup", "event", "outcome"),
    [
        ("dropped", "tool_outcome_unknown", "unknown"),  # sent; connection lost; it ran
        ("5xx", "tool_outcome_unknown", "unknown"),  # sent; the server failed after receiving
        ("4xx", "tool_refused", "refused"),  # the server refused the request
        ("error", "tool_result", "failed"),  # the tool ran and reported an error
    ],
)
def test_an_approved_call_records_what_the_answer_confirms(
    client: Any, org: Org, tools: Callable[[str], FakeMCPServer], resume_held: list[Any],
    held: list[uuid.UUID],
    setup: str, event: str, outcome: str,
) -> None:  # fmt: skip
    server = tools(PLAIN)
    run_id, approval_id = _approved(client, org, server)
    if setup == "dropped":

        def drop(_tool: str) -> None:
            raise httpx.ReadError("connection reset")

        server.in_flight = drop
    elif setup == "5xx":
        server.call_status_override = 502
    elif setup == "4xx":
        server.call_status_override = 403
    else:
        server.handlers["delete_page"] = lambda _args: ("page is locked", True)
    provider = FakeProvider([reply(FINAL)])
    result = execute(client, org, runner(client, server, provider), run_id)
    assert result["status"] == "succeeded", result
    assert _approval(client, org, approval_id).outcome == outcome
    types = _types(org, run_id)
    assert types.count(event) == 1
    for other in {"tool_outcome_unknown", "tool_refused", "tool_result"} - {event}:
        assert other not in types
    assert len(_unknown_audits(org, approval_id)) == (1 if outcome == "unknown" else 0)


def test_a_read_only_call_whose_answer_is_lost_is_reported_unknown(
    client: Any,
    org: Org,
    tools: Callable[[str], FakeMCPServer],
    held: list[uuid.UUID],
) -> None:
    from tests.integration.test_agents import make_agent, start

    server = tools(PLAIN)
    tool = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "search"}).json()
    agent = make_agent(org, template="tool_loop", config={"tools": [tool["ref"]]})
    run = start(org, agent["id"], "Which VPN client?").json()

    def drop(_tool: str) -> None:
        raise httpx.ReadTimeout("no answer")

    server.in_flight = drop
    provider = FakeProvider([
        reply('{"tool": "wiki_search", "arguments": {"query": "vpn"}}'), reply(FINAL),
    ])  # fmt: skip
    assert execute(client, org, runner(client, server, provider), run["id"])["status"] == (
        "succeeded"
    )
    payloads = [e["payload"] for e in events_of(org, run["id"])
                if e["type"] == "tool_outcome_unknown"]  # fmt: skip
    assert payloads == [{"tool": "wiki_search", "reason": "tool_server_timeout"}]
    assert "outcome of this call is unknown" in provider.calls[1].messages[-1].content


# ================================================================== database rules


def test_the_database_keeps_a_recorded_outcome_final(
    client: Any,
    org: Org,
    tools: Callable[[str], FakeMCPServer],
    resume_held: list[Any],
    held: list[uuid.UUID],
) -> None:
    from sqlalchemy.exc import DBAPIError

    server = tools(PLAIN)
    _, approval_id = _approved(client, org, server)
    db = client.app.state.agents.db
    ctx = task_context(org)
    aid = uuid.UUID(approval_id)

    async def attempt(sql: str, **params: Any) -> str:
        from sqlalchemy import text

        try:
            async with db.scoped(ctx) as session:
                await session.execute(text(sql), {"id": aid, **params})
        except DBAPIError as exc:
            return type(exc.orig).__name__ if exc.orig is not None else "error"
        return "ok"

    async def record(outcome: str, result: str | None = None) -> bool:
        async with db.scoped(ctx) as session:
            return await approval_repo.record_outcome(session, aid, outcome, result)

    update = "UPDATE approval_requests SET outcome = :o WHERE id = :id"
    # Not claimed yet: no outcome.
    assert client.portal.call(lambda: attempt(update, o="succeeded")) != "ok"
    assert client.portal.call(lambda: record("succeeded", "x")) is False

    async def claim() -> bool:
        async with db.scoped(ctx) as session:
            return await approval_repo.mark_executed(session, aid)

    assert client.portal.call(claim) is True
    assert client.portal.call(lambda: record("unknown")) is True
    assert client.portal.call(lambda: record("unknown")) is False  # recorded once
    assert client.portal.call(lambda: record("refused")) is False  # unknown never -> refused
    assert client.portal.call(lambda: attempt(update, o="refused")) != "ok"  # trigger too
    assert client.portal.call(lambda: record("succeeded", "late truth")) is True  # the truth
    assert client.portal.call(lambda: record("failed", "x")) is False  # final now
    assert client.portal.call(lambda: attempt(update, o="failed")) != "ok"
    set_result = "UPDATE approval_requests SET outcome_result = :r WHERE id = :id"
    assert client.portal.call(lambda: attempt(set_result, r="rewritten")) != "ok"
    clear = "UPDATE approval_requests SET outcome_result = NULL WHERE id = :id"
    assert client.portal.call(lambda: attempt(clear)) == "ok"
    final = _approval(client, org, approval_id)
    assert (final.outcome, final.outcome_result) == ("succeeded", None)
    listed = org.get(f"/v1/approvals/{approval_id}", "approver").json()
    assert listed["outcome"] == "succeeded"
    assert listed["executed"] is True
