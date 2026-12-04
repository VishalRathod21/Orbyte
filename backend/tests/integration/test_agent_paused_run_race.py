# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""MW-2 (multi-worker review, 2026-11-29): an overtaken executor never ends a run that another
executor paused for approval.

Reproduced deterministically before the fix: two executors resume one approved run; the winner
sends the call and pauses the run for a SECOND approval; the overtaken executor's next heartbeat
found the run "not running", treated that as a cancellation, and `_finish` (which only refused
FINISHED runs) cancelled the paused run, leaving the new approval pending on a cancelled run.

Now the executor's terminal transition is one conditional UPDATE (`finish_running`: only from
`running`) and a heartbeat that finds the run not running stops the executor (`RunSuperseded`).

Real PostgreSQL (``nexus_app``, forced RLS, guard triggers), Redis, Qdrant; the offline fake
model (answering by content, so the interleaving does not depend on who asks first); the
in-memory MCP server, so every external side effect is counted.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from nexus.modules.agents import repository as repo
from nexus.modules.agents import runner as runner_module
from nexus.modules.approvals import repository as approvals_repo
from nexus.modules.gateway.providers.base import ProviderRequest, ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.tools import registry as tool_registry
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org
from tests.integration.test_agents import (  # noqa: F401
    events_of,
    held,
    make_agent,
    start,
    task_context,
)
from tests.integration.test_approvals import (  # noqa: F401 - shared fixtures and helpers
    DELETE,
    FINAL,
    execute,
    mcp,
    org,
    paused_run,
    reply,
    resumed,
    runner,
)
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    upstream,
)


class ByContent(FakeProvider):
    """The model's answer depends on what it was shown, not on call order:
    told the call was already executed (Milestone 2.2: its outcome is unknown) -> finish; after
    two executed deletes -> finish; after one executed delete -> ask for the
    (approval-requiring) delete again."""

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        self.calls.append(request)
        text = " ".join(m.content for m in request.messages)
        taken = "already executed" in text or "outcome of this call is unknown" in text
        done = taken or text.count("returned a result") >= 2
        return reply(FINAL if done else DELETE)


def _deletes(server: FakeMCPServer) -> int:
    return sum(1 for c in server.calls if c["params"]["name"] == "delete_page")


def _pending(org: Org, run_id: str) -> list[str]:
    items = org.get("/v1/approvals", "approver", params={"status": "pending"}).json()["items"]
    return [p["id"] for p in items if p["run_id"] == run_id]


def _in_task(client: Any, org: Org, go: Any) -> Any:
    db = client.app.state.agents.db
    ctx = task_context(org)

    async def call() -> Any:
        return await go(lambda: db.scoped(ctx))

    return client.portal.call(call)


def _approval(client: Any, org: Org, approval_id: str) -> Any:
    async def go(tx: Any) -> Any:
        async with tx() as session:
            return await approvals_repo.lock(session, uuid.UUID(approval_id))

    return _in_task(client, org, go)


def _two_executors(client: Any, org: Org, mcp: FakeMCPServer, run_id: str) -> list[Any]:
    provider = ByContent()
    first, second = runner(client, mcp, provider), runner(client, mcp, provider)
    db = client.app.state.agents.db
    ctx = task_context(org)

    async def both() -> list[Any]:
        return list(
            await asyncio.gather(
                first.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id)),
                second.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id)),
                return_exceptions=True,
            )
        )

    outcomes: list[Any] = client.portal.call(both)
    return outcomes


class Overlap:
    """Instrumentation for one two-executor overlap on an approved run.

    Both executors first meet at the approved call (same decision snapshot). The overtaken one
    (it finds the call claimed and records its outcome as unknown, Milestone 2.2) is then held
    at its next heartbeat; the winner's call waits until it is held. What releases the
    overtaken executor depends on the order under test:
      "pause_first":  the winner has PAUSED the run (committed) -> order A, the MW-2 sequence;
      "finish_first": the winner has ENTERED its pause; the pause then waits until the other
                      executor has finished the run -> order B.
    Every hook is inert once ``active`` is off."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, order: str) -> None:
        self.active = True
        self.order = order
        self.arrived = 0
        self.loser: asyncio.Task[Any] | None = None
        self.loser_waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        decided_real = runner_module._Context._decided_call
        record_real = runner_module._Context._record
        heartbeat_real = repo.heartbeat
        call_real = tool_registry.call
        pause_real = runner_module.AgentRunner._pause
        finish_real = runner_module.AgentRunner._finish
        overlap = self

        async def decided(ctx: Any, spec: Any) -> str:
            if overlap.active:
                overlap.arrived += 1
                for _ in range(100):
                    if overlap.arrived >= 2:
                        break
                    await asyncio.sleep(0.05)
            return await decided_real(ctx, spec)

        async def record(ctx: Any, spec: Any, approval_id: Any, outcome: str, **kw: Any) -> str:
            if overlap.active and outcome == "unknown":  # the overtaken executor
                overlap.loser = asyncio.current_task()
            return await record_real(ctx, spec, approval_id, outcome, **kw)

        async def heartbeat(session: Any, run_id: Any) -> Any:
            if overlap.active and overlap.loser is asyncio.current_task():
                overlap.loser_waiting.set()
                await asyncio.wait_for(overlap.release.wait(), timeout=10)
            return await heartbeat_real(session, run_id)

        async def call(*args: Any, **kwargs: Any) -> Any:
            if overlap.active:
                await asyncio.wait_for(overlap.loser_waiting.wait(), timeout=10)
            return await call_real(*args, **kwargs)

        async def pause(runner_: Any, *args: Any, **kwargs: Any) -> Any:
            if overlap.active and overlap.order == "finish_first":
                overlap.release.set()
                await asyncio.wait_for(overlap.finished.wait(), timeout=10)
            result = await pause_real(runner_, *args, **kwargs)
            if overlap.active and overlap.order == "pause_first":
                overlap.release.set()
            return result

        async def finish(runner_: Any, *args: Any, **kwargs: Any) -> Any:
            result = await finish_real(runner_, *args, **kwargs)
            if result.get("status") != "skipped":
                overlap.finished.set()
            return result

        monkeypatch.setattr(runner_module._Context, "_decided_call", decided)
        monkeypatch.setattr(runner_module._Context, "_record", record)
        monkeypatch.setattr(repo, "heartbeat", heartbeat)
        monkeypatch.setattr(tool_registry, "call", call)
        monkeypatch.setattr(runner_module.AgentRunner, "_pause", pause)
        monkeypatch.setattr(runner_module.AgentRunner, "_finish", finish)


def _approved_run(client: Any, org: Org, mcp: FakeMCPServer) -> tuple[str, str]:
    run_id, approval_id = paused_run(client, org, mcp)
    decided = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text
    return run_id, approval_id


def test_an_overtaken_executor_cannot_cancel_a_run_paused_for_a_second_approval(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Order A (the reproduced MW-2 sequence): the winner PAUSES first, then the overtaken
    executor reaches its step boundary. The paused run and its second approval must survive,
    and approving that request must resume the run normally."""
    run_id, first_approval = _approved_run(client, org, mcp)
    overlap = Overlap(monkeypatch, order="pause_first")

    outcomes = _two_executors(client, org, mcp, run_id)

    assert overlap.arrived == 2, outcomes
    assert overlap.loser_waiting.is_set(), outcomes
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert run["status"] == "awaiting_approval", (run["status"], outcomes)  # MW-2: was cancelled
    assert {"status": "skipped", "reason": "superseded"} in outcomes, outcomes
    assert any(o.get("status") == "awaiting_approval" for o in outcomes), outcomes
    assert _deletes(mcp) == 1  # the first approval's call, once
    pending = _pending(org, run_id)
    assert len(pending) == 1, pending  # the second request, still actionable
    assert pending[0] != first_approval, pending
    types = [e["type"] for e in events_of(org, run_id)]
    assert "finished" not in types, types
    assert types[-1] == "approval_requested", types

    # The second request is approved and the run resumes and finishes normally.
    overlap.active = False
    decided = org.post(f"/v1/approvals/{pending[0]}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text
    assert (uuid.UUID(run_id), uuid.UUID(pending[0])) in resumed
    result = execute(client, org, runner(client, mcp, ByContent()), run_id)
    assert result["status"] == "succeeded", result
    assert _deletes(mcp) == 2  # one execution per approval, never more
    assert _approval(client, org, first_approval).executed
    assert _approval(client, org, pending[0]).executed
    assert _pending(org, run_id) == []
    events = events_of(org, run_id)
    types = [e["type"] for e in events]
    assert types.count("finished") == 1, types
    assert types[-1] == "finished", types
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "succeeded"


def test_when_the_other_executor_finishes_before_the_pause_no_request_is_created(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Order B: the overtaken executor FINISHES the run before the winner's pause commits. The
    pause must not resurrect a finished run or leave a request behind."""
    run_id, _ = _approved_run(client, org, mcp)
    overlap = Overlap(monkeypatch, order="finish_first")

    outcomes = _two_executors(client, org, mcp, run_id)

    assert overlap.arrived == 2, outcomes
    assert overlap.finished.is_set(), outcomes
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert run["status"] == "succeeded", (run["status"], outcomes)
    assert {"status": "skipped", "reason": "finished_elsewhere"} in outcomes, outcomes
    assert _deletes(mcp) == 1
    assert _pending(org, run_id) == []
    types = [e["type"] for e in events_of(org, run_id)]
    assert types.count("finished") == 1, types
    assert types[-1] == "finished", types
    assert types.count("approval_requested") == 1, types  # only the original request


def test_a_cancel_request_at_the_pause_still_cancels_the_running_run(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """A genuine cancellation of a RUNNING run is unchanged: the member asks to cancel while the
    executor is about to pause for a second approval; the run ends cancelled, no request."""
    run_id, _ = _approved_run(client, org, mcp)
    real_pause = runner_module.AgentRunner._pause

    async def cancel_then_pause(runner_: Any, transaction: Any, rid: Any, *args: Any) -> Any:
        async with transaction() as session:  # what POST /cancel does to a live running run
            await repo.request_cancel(session, rid)
        return await real_pause(runner_, transaction, rid, *args)

    monkeypatch.setattr(runner_module.AgentRunner, "_pause", cancel_then_pause)
    result = execute(client, org, runner(client, mcp, ByContent()), run_id)
    assert result == {"status": "cancelled", "error_code": None}, result
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert (run["status"], run["cancel_requested"]) == ("cancelled", True)
    assert _deletes(mcp) == 1  # the approved call before the cancel; nothing after
    assert _pending(org, run_id) == []
    types = [e["type"] for e in events_of(org, run_id)]
    assert types.count("finished") == 1, types
    assert types[-1] == "finished", types


def test_finish_running_changes_only_a_running_run(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    """The conditional transition itself, per state: running -> ended; paused and finished ->
    untouched (and a paused run keeps its pending request)."""
    agent = make_agent(org)
    running = uuid.UUID(start(org, agent["id"], "anything?").json()["id"])
    paused, approval_id = paused_run(client, org, mcp)

    async def go(tx: Any) -> tuple[Any, Any, Any]:
        async with tx() as session:
            assert await repo.claim(session, running, timeout_seconds=60, checkpoint={"x": 1})
        async with tx() as session:
            ended = await repo.finish_running(session, running, "cancelled")
        async with tx() as session:
            again = await repo.finish_running(session, running, "failed", error_code="x")
        async with tx() as session:
            untouched = await repo.finish_running(session, uuid.UUID(paused), "cancelled")
        return ended, again, untouched

    ended, again, untouched = _in_task(client, org, go)
    assert ended == 0  # the step count of the run it ended
    assert again is None  # finished: no second transition
    assert untouched is None  # paused: not ended
    finished_run = org.get(f"/v1/agent-runs/{running}", "member").json()
    assert (finished_run["status"], finished_run["error_code"]) == ("cancelled", None)
    assert org.get(f"/v1/agent-runs/{paused}", "member").json()["status"] == "awaiting_approval"
    assert _pending(org, paused) == [approval_id]
