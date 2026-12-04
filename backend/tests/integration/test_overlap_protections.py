# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Post-F1, checkpoint 3: what the DATABASE guarantees when two executors of the same work overlap.

The leased lock normally prevents overlap. ``test_tenant_tasks`` shows the one way it can still
happen: an owner whose event loop is frozen longer than its lease keeps working after a
replacement took the lock. These tests force the same overlap deterministically (two executors
on one event loop, held at a barrier until both are inside the critical step) and check what
the database-level protections still guarantee: approved tool calls and evaluation results.

Real PostgreSQL (``nexus_app``, forced RLS, the guard triggers), Redis, Qdrant; the offline fake
model provider; the in-memory MCP server, so every tool execution is counted.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext
from nexus.modules.agents import runner as runner_module
from nexus.modules.agents.runner import RunnerSettings
from nexus.modules.evaluations.executor import EvaluationExecutor
from nexus.modules.gateway.providers.base import ProviderRequest, ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org
from tests.integration.test_agents import events_of, held, task_context  # noqa: F401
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
from tests.integration.test_evaluations import dataset
from tests.integration.test_rag_api import (  # noqa: F401
    PLAN,
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    ready,
    upstream,
)


@pytest.fixture
def eval_held(client: Any) -> list[uuid.UUID]:
    """Evaluation runs stay queued (the API's evaluation dispatcher is replaced)."""
    published: list[uuid.UUID] = []

    async def dispatch(_: Any, run_id: uuid.UUID) -> None:
        published.append(run_id)

    client.app.state.evaluations._dispatch = dispatch
    return published


def _deletes(server: FakeMCPServer) -> int:
    return sum(1 for c in server.calls if c["params"]["name"] == "delete_page")


def test_two_overlapping_executors_send_an_approved_call_at_most_once(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    # `held` (MW-1 review): the run is not also dispatched to the fixture's in-process worker,
    # which would otherwise be a third, unplanned executor.
    """Both executors resume the same approved run and both load the decision before either
    acts on it (the window a frozen owner opens). The call must still be sent at most once."""
    run_id, approval_id = paused_run(client, org, mcp)
    decided = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    assert decided.status_code == 200, decided.text

    arrived: list[int] = []
    real = runner_module._Context._decided_call

    async def at_barrier(self: Any, spec: Any) -> str:
        arrived.append(1)
        for _ in range(100):  # wait (max 5 s) until the other executor is here too
            if len(arrived) >= 2:
                break
            await asyncio.sleep(0.05)
        return await real(self, spec)

    monkeypatch.setattr(runner_module._Context, "_decided_call", at_barrier)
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
    assert len(arrived) == 2, outcomes  # both really were inside the step together
    assert _deletes(mcp) <= 1, f"the approved call was sent {_deletes(mcp)} times: {outcomes}"
    assert _deletes(mcp) == 1  # and it was sent (the approval is honoured)
    final = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert final["status"] == "succeeded", (final, outcomes)
    types = [e["type"] for e in events_of(org, run_id)]
    # Milestone 2.2: the second executor saw the call taken. Either it recorded "unknown" before
    # the winner's answer (which then replaced it with the truth), or it found the winner's
    # recorded result and continued with it. It never reports a refusal.
    assert "tool_refused" not in types, types
    assert types.count("tool_outcome_unknown") <= 1, types
    approval = org.get(f"/v1/approvals/{approval_id}", "approver").json()
    assert approval["outcome"] == "succeeded", approval  # the truth, recorded once known


class SlowFake(FakeProvider):
    """Answers slowly enough that two executors interleave case by case."""

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        await asyncio.sleep(0.3)
        return await super().complete(request, time_left=time_left)


def test_two_overlapping_evaluation_executors_score_each_case_once(
    client: Any, org: Org, eval_held: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(org, PLAN)
    data = dataset(org)
    run = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={}).json()
    app = client.app
    app.state.gateway.providers["fake"] = SlowFake([reply("ninth of March [S1].")] * 6)
    settings = RunnerSettings(default_model="echo", min_score=0.0, second_hop=False,
                              lexical=False, temperature=None)  # fmt: skip
    first = EvaluationExecutor(app.state.gateway, app.state.retriever, settings)
    second = EvaluationExecutor(app.state.gateway, app.state.retriever, settings)
    ctx = TenantContext(
        org.tenant_id, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_EVALUATION
    )
    db = app.state.evaluations.db
    inside: list[int] = []
    real_answer = EvaluationExecutor._answer

    async def at_barrier(self: Any, *args: Any, **kwargs: Any) -> Any:
        if len(inside) < 2:  # the first case of each executor: wait until both are here
            inside.append(1)
            for _ in range(100):
                if len(inside) >= 2:
                    break
                await asyncio.sleep(0.05)
        return await real_answer(self, *args, **kwargs)

    monkeypatch.setattr(EvaluationExecutor, "_answer", at_barrier)

    async def both() -> list[Any]:
        go = [x.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run["id"])) for x in (first, second)]
        return list(await asyncio.gather(*go, return_exceptions=True))

    outcomes = client.portal.call(both)
    body = org.get(f"/v1/evals/runs/{run['id']}", "member").json()
    positions = sorted(r["position"] for r in body["results"])
    assert len(inside) == 2, outcomes  # both executors really were scoring at the same time
    assert positions == [1, 2, 3], (positions, outcomes)  # never a duplicate result
    # Record what happened to liveness (reported, see the overnight audit).
    print(  # noqa: T201 - evidence line for the overnight audit report
        "F3-EVAL-OVERLAP", body["status"], [type(o).__name__ if isinstance(o, BaseException)
                                               else o for o in outcomes])  # fmt: skip
