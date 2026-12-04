# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""MW-1 (multi-worker validation, 2026-11-29): no event is appended to a run that is not running.

Reproduced on the real two-worker stack: when two executors overlap on one run (a missing done
marker or a worker frozen past its lease), the one that lost the race appended `tool_result` and
`step` AFTER the other had written `finished`. The executor's events (`_Context.emit`) are now
written with ``add_live_event``, which inserts only while the run is ``running`` and locks the
row in that same statement, so a concurrent finish is waited for and then seen.

Real PostgreSQL (``nexus_app``, forced RLS, the guard and seq triggers), Redis and Qdrant; the
offline fake model provider; the in-memory MCP server, so every tool execution is counted.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from nexus.modules.agents import repository as repo
from nexus.modules.agents import runner as runner_module
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.tools import registry as tool_registry
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org
from tests.integration.test_agents import events_of, held, make_agent, start, task_context  # noqa: F401
from tests.integration.test_approvals import (  # noqa: F401 - shared fixtures and helpers
    FINAL,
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

TERMINAL = {
    "succeeded": None,
    "failed": "internal_error",
    "cancelled": None,
    "timed_out": "deadline",
}


def _run(client: Any, org: Org, go: Any) -> Any:
    db = client.app.state.agents.db
    ctx = task_context(org)

    async def call() -> Any:
        return await go(lambda: db.scoped(ctx))

    return client.portal.call(call)


def _queued(org: Org) -> uuid.UUID:
    agent = make_agent(org)
    return uuid.UUID(start(org, agent["id"], "anything?").json()["id"])


def _claimed(client: Any, org: Org) -> uuid.UUID:
    run_id = _queued(org)

    async def go(tx: Any) -> None:
        async with tx() as session:
            assert await repo.claim(session, run_id, timeout_seconds=60, checkpoint={})
            await repo.add_event(session, run_id, "started", {"template": "rag_qa"})

    _run(client, org, go)
    return run_id


def _live(client: Any, org: Org, run_id: uuid.UUID, event: str = "step") -> int | None:
    async def go(tx: Any) -> int | None:
        async with tx() as session:
            return await repo.add_live_event(session, run_id, event, {"probe": True})

    result: int | None = _run(client, org, go)
    return result


def _types(org: Org, run_id: uuid.UUID) -> list[str]:
    return [e["type"] for e in events_of(org, str(run_id))]


def test_an_active_run_takes_events_in_order(client: Any, org: Org, held: list[uuid.UUID]) -> None:
    run_id = _claimed(client, org)
    assert _live(client, org, run_id, "step") == 2
    assert _live(client, org, run_id, "retrieved") == 3
    events = events_of(org, str(run_id))
    assert [(e["seq"], e["type"]) for e in events] == [(1, "started"), (2, "step"),
                                                       (3, "retrieved")]  # fmt: skip


@pytest.mark.parametrize("status", sorted(TERMINAL))
def test_a_finished_run_takes_no_more_events(
    client: Any, org: Org, held: list[uuid.UUID], status: str
) -> None:
    run_id = _claimed(client, org)
    assert _live(client, org, run_id) == 2

    async def finish(tx: Any) -> None:
        async with tx() as session:
            assert await repo.lock_run(session, run_id) is not None
            await repo.set_status(session, run_id, status, error_code=TERMINAL[status])
            await repo.add_event(session, run_id, "finished", {"status": status})

    _run(client, org, finish)
    before = events_of(org, str(run_id))
    assert _live(client, org, run_id, "tool_result") is None
    assert _live(client, org, run_id, "step") is None
    after = events_of(org, str(run_id))
    assert after == before  # history untouched, nothing after `finished`
    assert [e["type"] for e in after] == ["started", "step", "finished"]


def test_a_queued_run_takes_no_executor_events(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    run_id = _queued(org)
    assert _live(client, org, run_id) is None
    assert _types(org, run_id) == []


def test_a_run_paused_for_approval_takes_no_executor_events(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    run_id, _ = paused_run(client, org, mcp)
    before = _types(org, uuid.UUID(run_id))
    assert before[-1] == "approval_requested"
    assert _live(client, org, uuid.UUID(run_id), "tool_result") is None
    assert _types(org, uuid.UUID(run_id)) == before


def test_an_event_racing_a_finish_waits_for_it_and_is_refused(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    """The finish holds the row (status set, `finished` written, not yet committed) while an
    overtaken executor tries to append. The append must wait, then see the committed status."""
    run_id = _claimed(client, org)

    async def go(tx: Any) -> tuple[bool, int | None]:
        async def late() -> int | None:
            async with tx() as session:
                return await repo.add_live_event(session, run_id, "tool_result", {"late": True})

        async with tx() as session:
            assert await repo.lock_run(session, run_id) is not None
            await repo.set_status(session, run_id, "succeeded")
            await repo.add_event(session, run_id, "finished", {"status": "succeeded"})
            racer = asyncio.create_task(late())
            await asyncio.sleep(0.5)
            blocked = not racer.done()
        return blocked, await racer

    blocked, seq = _run(client, org, go)
    assert blocked  # it waited on the row lock instead of reading a stale `running`
    assert seq is None
    assert _types(org, run_id) == ["started", "finished"]


def test_an_event_committed_before_a_finish_keeps_its_place(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    """The other order: the executor's event wins the row lock, so it lands BEFORE `finished`."""
    run_id = _claimed(client, org)

    async def go(tx: Any) -> int | None:
        async def finish() -> None:
            async with tx() as session:
                assert await repo.lock_run(session, run_id) is not None
                await repo.set_status(session, run_id, "succeeded")
                await repo.add_event(session, run_id, "finished", {"status": "succeeded"})

        async with tx() as session:
            seq = await repo.add_live_event(session, run_id, "step", {"first": True})
            finisher = asyncio.create_task(finish())
            await asyncio.sleep(0.3)
            assert not finisher.done()  # the finish waits for the event's transaction
        await finisher
        return seq

    assert _run(client, org, go) == 2
    assert [(e["seq"], e["type"]) for e in events_of(org, str(run_id))] == [
        (1, "started"), (2, "step"), (3, "finished")]  # fmt: skip


def _deletes(server: FakeMCPServer) -> int:
    return sum(1 for c in server.calls if c["params"]["name"] == "delete_page")


def test_an_overtaken_executor_writes_nothing_after_the_run_finished(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    # `held`: the run is not also dispatched to the fixture's in-process worker, so exactly the
    # two executors below run it (a third would make the interleaving nondeterministic).
    """The multi-worker sequence (s8c): two executors resume the same approved run. One wins the
    compare-and-set and sends the call, which is slow; the other finds it claimed (Milestone
    2.2: records the outcome as unknown), asks the model and finishes the run. Then the slow
    call returns. Before the fix the first executor appended `tool_result` and `step` after
    `finished`."""
    run_id, approval_id = paused_run(client, org, mcp)
    decided = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text

    arrived: list[int] = []
    finished = asyncio.Event()
    real_decided = runner_module._Context._decided_call
    real_finish = runner_module.AgentRunner._finish
    real_call = tool_registry.call

    async def at_barrier(self: Any, spec: Any) -> str:
        arrived.append(1)
        for _ in range(100):  # both executors hold the same decision snapshot
            if len(arrived) >= 2:
                break
            await asyncio.sleep(0.05)
        return await real_decided(self, spec)

    async def slow_call(*args: Any, **kwargs: Any) -> Any:
        await asyncio.wait_for(finished.wait(), timeout=10)  # returns after the other finished
        return await real_call(*args, **kwargs)

    async def finish(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = await real_finish(self, *args, **kwargs)
        finished.set()
        return result

    monkeypatch.setattr(runner_module._Context, "_decided_call", at_barrier)
    monkeypatch.setattr(tool_registry, "call", slow_call)
    monkeypatch.setattr(runner_module.AgentRunner, "_finish", finish)
    provider = FakeProvider([reply(FINAL), reply(FINAL)])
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

    outcomes = client.portal.call(both)
    assert len(arrived) == 2, outcomes
    assert _deletes(mcp) == 1, outcomes  # the approved call: exactly once
    events = events_of(org, run_id)
    types = [e["type"] for e in events]
    assert types.count("finished") == 1
    assert types[-1] == "finished", types  # nothing after `finished` (the MW-1 symptom)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))  # gap-free order
    assert "tool_result" not in types  # the overtaken executor's result was not appended
    assert types.count("tool_outcome_unknown") == 1  # what the finishing executor knew
    # ...but the truth is still recorded on the approval when the slow call returns (2.2)
    approval = org.get(f"/v1/approvals/{approval_id}", "approver").json()
    assert approval["outcome"] == "succeeded", approval
    assert _result_kept(client, org, approval_id) is False  # its text left with the run
    final = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert final["status"] == "succeeded", final
    statuses = sorted(o["status"] for o in outcomes)
    assert statuses == ["skipped", "succeeded"], outcomes
    assert {"status": "skipped", "reason": "superseded"} in outcomes  # it stopped, untouched


def _result_kept(client: Any, org: Org, approval_id: str) -> bool:
    from nexus.modules.approvals import repository as approval_repo

    db = client.app.state.agents.db

    async def go() -> bool:
        async with db.scoped(task_context(org)) as session:
            found = await approval_repo.lock(session, uuid.UUID(approval_id))
        return found is not None and found.outcome_result is not None

    return bool(client.portal.call(go))
