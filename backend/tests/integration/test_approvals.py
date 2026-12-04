# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Human approval of tool calls and the agent guardrails end to end (migration 0025, ADR-0046).

Real PostgreSQL (``nexus_app``, forced RLS) and the full API; the MCP server is in memory and the
runner is driven directly on the API's event loop (the resume task is recorded, then executed the
way the agent-worker would).
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import asyncpg
import httpx
import pytest

from nexus.modules.agents.runner import AgentRunner, RunnerSettings
from nexus.modules.gateway.providers.base import ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.tools.servers import parse_servers
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import app_connection, set_ctx, superuser
from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    events_of,
    held,
    make_agent,
    start,
    task_context,
)
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401
    PLAN,
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    ready,
    upstream,
)
from tests.integration.test_tools import SERVERS_TOML

AWS = "AKIA" + "ABCDEFGHIJKLMNOP"  # a well-formed test value, not a credential


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(
        client, with_roles=("owner", "admin", "developer", "member", "approver", "viewer")
    )


@pytest.fixture
def mcp(client: Any) -> FakeMCPServer:
    server = FakeMCPServer()
    servers = parse_servers(SERVERS_TOML, source="test", deployed=False, env={})
    app = client.app
    app.state.tools.servers = servers
    app.state.tools.client = httpx.AsyncClient(transport=server.transport())
    app.state.agents.servers = servers
    return server


@pytest.fixture
def resumed(client: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def resume(_: Any, run_id: uuid.UUID, approval_id: uuid.UUID) -> None:
        calls.append((run_id, approval_id))

    client.app.state.approvals._resume = resume
    return calls


def reply(text: str) -> ProviderResult:
    return ProviderResult(text, "stop", 60, 9, provider_request_id="fake-approval")


DELETE = '{"tool": "wiki_delete_page", "arguments": {"page": "Old VPN"}}'
FINAL = '{"final": "INSUFFICIENT_EVIDENCE"}'


def runner(client: Any, mcp: FakeMCPServer, provider: FakeProvider, ttl: int = 3600) -> AgentRunner:
    app = client.app
    app.state.gateway.providers["fake"] = provider
    return AgentRunner(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=False, lexical=False,
                       temperature=None),
        approval_ttl_seconds=ttl, servers=app.state.agents.servers,
        client=httpx.AsyncClient(transport=mcp.transport()),
    )  # fmt: skip


def execute(client: Any, org: Org, agent_runner: AgentRunner, run_id: str) -> Any:
    db = client.app.state.agents.db
    ctx = task_context(org)

    async def go() -> Any:
        return await agent_runner.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id))

    return client.portal.call(go)


def paused_run(
    client: Any, org: Org, mcp: FakeMCPServer, who: str = "member", ttl: int = 3600
) -> tuple[str, str]:
    """A run of a delete_page agent, paused at its approval. Returns (run id, approval id)."""
    tool = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "delete_page"})
    if tool.status_code == 409:  # already registered in this workspace
        tool_ref = next(
            t["ref"] for t in org.get("/v1/tools", "member").json()["items"]
            if t["tool"] == "delete_page"
        )  # fmt: skip
    else:
        tool_ref = tool.json()["ref"]
    agent = make_agent(org, template="tool_loop", config={"tools": [tool_ref]})
    run = start(org, agent["id"], "Remove the old VPN page", who).json()
    result = execute(
        client, org, runner(client, mcp, FakeProvider([reply(DELETE)]), ttl), run["id"]
    )
    assert result["status"] == "awaiting_approval", result
    return run["id"], result["approval_id"]


# ================================================================== the flow


def test_a_side_effecting_call_waits_for_an_approver(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]], migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    run_id, approval_id = paused_run(client, org, mcp)
    assert mcp.calls == []  # nothing executed before the decision
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert run["status"] == "awaiting_approval"
    assert "approval_requested" in [e["type"] for e in events_of(org, run_id)]

    pending = org.get("/v1/approvals", "approver", params={"status": "pending"}).json()["items"]
    assert [p["id"] for p in pending] == [approval_id]
    item = pending[0]
    assert item["arguments"] == {"page": "Old VPN"}  # exactly what would be sent
    assert (item["server"], item["server_tool"], item["tool"]) == ("wiki", "delete_page",
                                                                   "wiki_delete_page")  # fmt: skip
    assert item["run_input"] == "Remove the old VPN page"
    assert org.get("/v1/approvals", "member").status_code == 403  # no approvals:decide

    decided = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={"note": "ok"})
    assert decided.status_code == 200, decided.text
    assert (decided.json()["status"], decided.json()["note"]) == ("approved", "ok")
    assert resumed == [(uuid.UUID(run_id), uuid.UUID(approval_id))]
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "running"

    # The agent-worker continues the run: the approved call runs once, with the stored arguments.
    provider = FakeProvider([reply(FINAL)])
    assert execute(client, org, runner(client, mcp, provider), run_id) == {
        "status": "succeeded", "error_code": None,
    }  # fmt: skip
    assert [c["params"] for c in mcp.calls] == [
        {"name": "delete_page", "arguments": {"page": "Old VPN"}}
    ]
    assert len(provider.calls) == 1  # the model was not asked again for the paused call
    after = org.get(f"/v1/approvals/{approval_id}", "approver").json()
    assert (after["executed"], after["arguments"]) == (True, None)  # hash kept, arguments gone
    again = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    assert (again.status_code, again.json()["code"]) == (409, "approval_already_decided")


def test_a_rejection_tells_the_model_and_executes_nothing(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:  # fmt: skip
    run_id, approval_id = paused_run(client, org, mcp)
    resp = org.post(f"/v1/approvals/{approval_id}/reject", "approver",
                    json={"note": "Keep the page until March."})  # fmt: skip
    assert resp.json()["status"] == "rejected"
    assert resp.json()["arguments"] is None
    provider = FakeProvider([reply(FINAL)])
    assert execute(client, org, runner(client, mcp, provider), run_id)["status"] == "succeeded"
    assert mcp.calls == []
    told = provider.calls[0].messages[-1].content
    assert "an approver rejected this call" in told
    assert "Keep the page until March." in told


async def test_the_person_who_started_the_run_cannot_approve_it(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]], migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    _, approval_id = paused_run(client, org, mcp, who="owner")  # owners may also decide
    resp = org.post(f"/v1/approvals/{approval_id}/approve", "owner", json={})
    assert (resp.status_code, resp.json()["code"]) == (403, "approval_self_decision")
    assert resumed == []
    async with superuser(migrated_postgres) as su:
        audit = await su.fetch(
            "SELECT action, outcome FROM audit_log WHERE tenant_id = $1 AND resource_id = $2",
            org.tenant_id, approval_id,
        )  # fmt: skip
    assert [(r["action"], r["outcome"]) for r in audit] == [("approval.approved", "denied")]
    # Someone else may decide it.
    assert org.post(f"/v1/approvals/{approval_id}/approve", "admin", json={}).status_code == 200


def test_an_undecided_request_expires_and_ends_the_run(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:  # fmt: skip
    run_id, approval_id = paused_run(client, org, mcp, ttl=1)
    other_run, other_approval = paused_run(client, org, mcp, ttl=1)
    time.sleep(1.5)
    # Deciding an expired request refuses and ends its run.
    resp = org.post(f"/v1/approvals/{other_approval}/approve", "approver", json={})
    assert (resp.status_code, resp.json()["code"]) == (409, "approval_expired")
    # Listing applies expiry to the rest.
    items = {i["id"]: i for i in org.get("/v1/approvals", "approver").json()["items"]}
    assert items[approval_id]["status"] == "expired"
    assert items[approval_id]["arguments"] is None
    for rid in (run_id, other_run):
        body = org.get(f"/v1/agent-runs/{rid}", "member").json()
        assert (body["status"], body["error_code"]) == ("timed_out", "approval_expired")
    assert resumed == []
    assert mcp.calls == []


def test_cancelling_a_waiting_run_cancels_its_request(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:  # fmt: skip
    run_id, approval_id = paused_run(client, org, mcp)
    assert org.post(f"/v1/agent-runs/{run_id}/cancel", "member").json()["status"] == "cancelled"
    request = org.get(f"/v1/approvals/{approval_id}", "approver").json()
    assert (request["status"], request["arguments"]) == ("cancelled", None)
    resp = org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    assert resp.json()["code"] == "approval_already_decided"


async def test_an_approved_call_is_never_executed_twice(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]], migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    run_id, approval_id = paused_run(client, org, mcp)
    org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={})
    # A first delivery marked the call executed and died before its checkpoint.
    async with app_connection(migrated_postgres) as conn, conn.transaction():
        await set_ctx(conn, org.tenant_id)
        await conn.execute(
            "UPDATE approval_requests SET executed = true, arguments = NULL WHERE id = $1",
            uuid.UUID(approval_id),
        )
    provider = FakeProvider([reply(FINAL)])
    assert execute(client, org, runner(client, mcp, provider), run_id)["status"] == "succeeded"
    assert mcp.calls == []
    # Milestone 2.2: nothing proves whether that call ran: unknown, never "refused" or resent.
    assert "outcome of this call is unknown" in provider.calls[0].messages[-1].content


# ================================================================== guardrails


def test_secrets_never_reach_a_tool_or_an_approver(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    tool = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "search"}).json()
    agent = make_agent(org, template="tool_loop", config={"tools": [tool["ref"]]})
    run = start(org, agent["id"], "Find the VPN page").json()
    provider = FakeProvider([
        reply(json.dumps({"tool": "wiki_search", "arguments": {"query": f"vpn {AWS}"}})),
        reply(FINAL),
    ])  # fmt: skip
    assert execute(client, org, runner(client, mcp, provider), run["id"])["status"] == "succeeded"
    assert mcp.calls == []
    refused = [e["payload"] for e in events_of(org, run["id"]) if e["type"] == "tool_refused"]
    assert refused == [{"tool": "wiki_search", "reason": "sensitive_data"}]


def test_secrets_are_redacted_from_a_stored_answer(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    ready(org, PLAN)
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    provider = FakeProvider([reply(f"The launch moves to March [S1]. Use key {AWS}.")])
    assert execute(client, org, runner(client, mcp, provider), run["id"])["status"] == "succeeded"
    output = org.get(f"/v1/agent-runs/{run['id']}", "member").json()["output"]
    assert AWS not in output["answer"]
    assert "[REDACTED]" in output["answer"]
    assert output["redacted"] == ["api_key"]


# ================================================================== database guarantees


async def _exec(pg: PostgresInfo, org: Org, user: uuid.UUID | None, sql: str, *args: Any) -> None:
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, org.tenant_id, user)
        await conn.execute(sql, *args)


async def test_the_database_enforces_the_decision_rules(
    client: Any, org: Org, mcp: FakeMCPServer, held: list[uuid.UUID],
    resumed: list[tuple[uuid.UUID, uuid.UUID]], migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    _, approval_id = paused_run(client, org, mcp)
    aid = uuid.UUID(approval_id)
    member = org.accounts["member"].user_id
    approver = org.accounts["approver"].user_id
    decide = "UPDATE approval_requests SET status = 'approved', decided_by = $2 WHERE id = $1"
    # The requester cannot decide, even directly in SQL.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _exec(migrated_postgres, org, member, decide, aid, member)
    # A decision is recorded by the deciding user, not in someone else's name.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _exec(migrated_postgres, org, member, decide, aid, approver)
    # Arguments can only be cleared, never replaced; executed needs an approval first.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _exec(migrated_postgres, org, approver,
                    "UPDATE approval_requests SET arguments = '{\"page\": \"Home\"}' WHERE id = $1",
                    aid)  # fmt: skip
    with pytest.raises(asyncpg.CheckViolationError):
        await _exec(migrated_postgres, org, approver,
                    "UPDATE approval_requests SET executed = true WHERE id = $1", aid)  # fmt: skip
    await _exec(migrated_postgres, org, approver, decide, aid, approver)
    for sql in (
        "UPDATE approval_requests SET status = 'rejected' WHERE id = $1",
        "UPDATE approval_requests SET note = 'changed' WHERE id = $1",
        "DELETE FROM approval_requests WHERE id = $1",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _exec(migrated_postgres, org, approver, sql, aid)
    async with superuser(migrated_postgres) as su:
        row = await su.fetchrow(
            "SELECT status, decided_by, decided_at FROM approval_requests WHERE id = $1", aid
        )
    assert (row["status"], row["decided_by"]) == ("approved", approver)
    assert row["decided_at"] is not None
