# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Admin overview and workspace policies end to end (Phase 9, ADR-0048)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from nexus.modules.tools.servers import parse_servers
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org, key_headers, new_org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    held,
    make_agent,
    run_directly,
    start,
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


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "developer", "member", "viewer"))


@pytest.fixture
def mcp(client: Any) -> FakeMCPServer:
    server = FakeMCPServer()
    servers = parse_servers(SERVERS_TOML, source="test", deployed=False, env={})
    app = client.app
    app.state.tools.servers = servers
    app.state.tools.client = httpx.AsyncClient(transport=server.transport())
    app.state.agents.servers = servers
    return server


def policy(org: Org, **settings: Any) -> None:
    resp = org.patch("/v1/tenant", "owner", json={"settings": settings})
    assert resp.status_code == 200, resp.text


def test_the_overview_counts_without_content(
    org: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    ready(org, PLAN, name="launch-plan.md")
    org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "delete_page"})
    agent = make_agent(org)
    start(org, agent["id"], "When does the launch move?")
    body = org.get("/v1/admin/overview", "admin").json()
    assert body["members"]["total"] == 5
    assert body["members"]["by_role"]["member"] == 1
    assert body["documents"]["by_status"] == {"ready": 1}
    assert body["documents"]["by_trust"] == {"clean": 1}
    assert (body["agents"]["total"], body["agents"]["enabled"]) == (1, 1)
    assert body["agents"]["runs_last_30_days"] == {"queued": 1}
    assert body["agents"]["pending_approvals"] == 0
    assert body["tools"] == {"total": 1, "enabled": 1, "requires_approval": 1}
    assert body["evaluations"] == {"datasets": 0, "last_pass_rate": None}
    assert body["policies"]["agents_enabled"] is None  # unset: on
    dumped = json.dumps(body)
    for content in ("launch-plan", "ninth of March", "When does the launch move"):
        assert content not in dumped


def test_the_overview_reports_recent_model_usage(
    org: Org, client: Any, held: list[uuid.UUID]
) -> None:
    """Milestone 3 (found by the Operations band against the real stack): with model calls in the
    last 30 days the usage rows hold a date, which made the response fail with 500."""
    ready(org, PLAN, name="launch-plan.md")
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    run_directly(client, org, run["id"])  # one model call through the gateway's system path
    resp = org.get("/v1/admin/overview", "owner")
    assert resp.status_code == 200, resp.text
    rows = resp.json()["usage_last_30_days"]
    assert rows, "the run's model call is in the usage summary"
    day = rows[0]["day"]
    assert isinstance(day, str)
    assert len(day) == 10  # an ISO date (YYYY-MM-DD), as GET /v1/llm/usage returns it
    assert day[4] == "-"
    usage = org.get("/v1/llm/usage", "owner").json()["items"]
    assert {r["day"] for r in usage} == {r["day"] for r in rows}


def test_only_owners_and_admins_see_the_overview(org: Org) -> None:
    assert org.get("/v1/admin/overview", "owner").status_code == 200
    for who in ("developer", "member", "viewer"):
        assert org.get("/v1/admin/overview", who).status_code == 403, who
    key = key_headers(org.api_key("developer", name="bot")["secret"])
    assert org.get("/v1/admin/overview", key).status_code == 403


def test_switching_agents_off(client: Any, org: Org, held: list[uuid.UUID]) -> None:
    agent = make_agent(org)
    queued = start(org, agent["id"], "anything?").json()
    policy(org, agents_enabled=False)
    resp = start(org, agent["id"], "anything?")
    assert (resp.status_code, resp.json()["code"]) == (403, "agents_disabled_by_policy")
    # A run queued before the switch is refused when the worker picks it up.
    assert run_directly(client, org, queued["id"]) == {
        "status": "failed", "reason": "agents_disabled_by_policy",
    }  # fmt: skip
    policy(org, agents_enabled=True)
    assert start(org, agent["id"], "anything?").status_code == 202
    assert org.get("/v1/admin/overview", "owner").json()["policies"]["agents_enabled"] is True


def test_switching_registered_tools_off(
    org: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    tool = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "search"}).json()
    agent = make_agent(org, template="tool_loop", config={"tools": [tool["ref"]]})
    policy(org, tools_enabled=False)
    resp = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "delete_page"})
    assert (resp.status_code, resp.json()["code"]) == (403, "tools_disabled_by_policy")
    listed = org.get("/v1/tools", "member").json()["items"]
    assert listed[0]["unusable_reason"] == "tools_disabled_by_policy"
    resp = start(org, agent["id"], "Which VPN client?")
    assert (resp.status_code, resp.json()["code"]) == (409, "agent_tool_unavailable")
    # Built-in document search is not affected.
    builtin = make_agent(org, template="tool_loop", config={"tools": ["search_documents"]})
    assert start(org, builtin["id"], "anything?").status_code == 202
