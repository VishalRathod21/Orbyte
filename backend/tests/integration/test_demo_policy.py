# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""The public demo's promise "no agents, no tools", proven without leaning on a missing model.

The read-only demo (deploy/cloud-demo) runs without an inference model, so an agent run would
also fail there for lack of one. That is a coincidence, not a control. These tests give the
workspace a WORKING model (the offline fake provider) and working tool servers, show that runs
and tools work, and then show that the demo's two controls refuse them anyway:

* **authorization**: a visitor is a viewer, and a viewer may not create, change or run agents,
  register or enable tools, or decide approvals;
* **workspace policy**: ``seed_demo.py`` sets ``agents_enabled`` and ``tools_enabled`` to false,
  and then nobody in the workspace, whatever the role, starts a run or registers a tool.

The refusals name their own reason: authorization answers 403 "Forbidden" with no code, the
policy answers ``agents_disabled_by_policy`` or ``tools_disabled_by_policy``. Neither is
``agent_model_unavailable``, which is what a missing model answers. Every test also
checks that another workspace, and this one once the policy is lifted, work as before.

Isolated fixtures only: Testcontainers, the fake provider and a fake MCP server.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from nexus.modules.tools.servers import parse_servers
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    held,
    make_agent,
    run_directly,
    start,
)
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    upstream,
)
from tests.integration.test_tools import SERVERS_TOML

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]
MODEL_UNAVAILABLE = "agent_model_unavailable"
EVERYONE = ("owner", "admin", "developer", "member", "viewer")


@pytest.fixture
def org(client: Any) -> Org:
    """The demo workspace's shape: an owner, the demo host (admin), a visitor (viewer), and two
    roles the demo never hands out, to show the policy binds them too."""
    return new_org(client, with_roles=EVERYONE)


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "developer", "member"))


@pytest.fixture
def mcp(client: Any) -> FakeMCPServer:
    server = FakeMCPServer()
    servers = parse_servers(SERVERS_TOML, source="test", deployed=False, env={})
    app = client.app
    app.state.tools.servers = servers
    app.state.tools.client = httpx.AsyncClient(transport=server.transport())
    app.state.agents.servers = servers
    return server


@pytest.fixture(scope="module")
def seed() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "cloud_demo_seed", REPO / "deploy" / "cloud-demo" / "seed_demo.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _SeedApi:
    """seed_demo.py's ``Api``, pointed at the in-process API as the workspace owner."""

    def __init__(self, org: Org) -> None:
        self.org = org
        self.calls: list[tuple[str, str]] = []

    def call(self, method: str, path: str, *, body: Any = None, **_: Any) -> tuple[int, Any]:
        self.calls.append((method, path))
        send = {"GET": self.org.get, "PATCH": self.org.patch}[method]
        resp = send(path, "owner", **({"json": body} if body is not None else {}))
        assert resp.status_code == 200, resp.text
        return resp.status_code, resp.json()


def apply_demo_policy(seed: ModuleType, org: Org) -> _SeedApi:
    """Exactly what seeding the demo does to the workspace: the script's own function."""
    api = _SeedApi(org)
    seed.switch_off_agents_and_tools(api)
    return api


def refusal(resp: httpx.Response) -> tuple[int, str | None]:
    return resp.status_code, resp.json().get("code")


def forbidden(resp: httpx.Response) -> bool:
    """Refused by authorization (the role lacks the permission): 403 "Forbidden", no code."""
    body = resp.json()
    return resp.status_code == 403 and body.get("title") == "Forbidden" and "code" not in body


def model_is_available(client: Any) -> bool:
    agents = client.app.state.agents
    route = agents.gateway.routes.get(agents.default_model) if agents.gateway else None
    return route is not None and not route.external and not route.quality


# ------------------------------------------------------------ authorization (the viewer role)


def test_a_demo_viewer_cannot_create_change_or_run_agents_although_a_model_is_available(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    assert model_is_available(client)
    # Control: with this model, the roles that may do these things can. Nothing is switched off.
    agent = make_agent(org, who="admin")
    assert start(org, agent["id"], "anything?", who="member").status_code == 202
    assert len(held) == 1

    created = org.post("/v1/agents", "viewer", json={"name": "mine", "template": "rag_qa"})
    changed = org.patch(f"/v1/agents/{agent['id']}", "viewer", json={"enabled": True})
    ran = start(org, agent["id"], "anything?", who="viewer")
    for resp in (created, changed, ran):
        assert forbidden(resp), resp.text
        assert MODEL_UNAVAILABLE not in resp.text
    assert len(held) == 1  # the viewer's attempt queued nothing
    names = [a["name"] for a in org.get("/v1/agents", "admin").json()["items"]]
    assert "mine" not in names


def test_a_demo_viewer_cannot_register_enable_or_approve_tools(
    org: Org, mcp: FakeMCPServer
) -> None:
    # Control: a developer registers a tool; the servers and the registry work.
    registered = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "search"})
    assert registered.status_code == 201, registered.text
    tool = registered.json()

    attempts = [
        org.post("/v1/tools", "viewer", json={"server": "wiki", "tool": "delete_page"}),
        org.patch(f"/v1/tools/{tool['id']}", "viewer", json={"enabled": True}),
        org.patch(f"/v1/tools/{tool['id']}", "viewer", json={"enabled": False}),
        org.post(f"/v1/approvals/{uuid.uuid4()}/approve", "viewer", json={}),
        org.post(f"/v1/approvals/{uuid.uuid4()}/reject", "viewer", json={}),
    ]
    for resp in attempts:
        assert forbidden(resp), resp.text
    listed = org.get("/v1/tools", "developer").json()["items"]
    assert [(t["tool"], t["enabled"]) for t in listed] == [("search", tool["enabled"])]
    # Nothing a viewer did reached a tool server as a call.
    assert mcp.calls == []
    assert mcp.executions == []


def test_a_demo_viewer_cannot_lift_the_policy(seed: ModuleType, org: Org) -> None:
    apply_demo_policy(seed, org)
    for who in ("viewer", "member", "developer"):
        resp = org.patch(
            "/v1/tenant", who, json={"settings": {"agents_enabled": True, "tools_enabled": True}}
        )
        assert forbidden(resp), who
    settings = org.get("/v1/tenant", "owner").json()["settings"]
    assert settings["agents_enabled"] is False
    assert settings["tools_enabled"] is False


# ------------------------------------------------------------------ workspace policy (seeding)


def test_the_demo_policy_refuses_every_role_although_a_model_is_available(
    client: Any, seed: ModuleType, org: Org, other: Org, held: list[uuid.UUID]
) -> None:
    assert model_is_available(client)
    agent = make_agent(org, who="admin")
    queued = start(org, agent["id"], "before the policy", who="member")
    assert queued.status_code == 202  # control: the model and the agent work

    api = apply_demo_policy(seed, org)
    assert ("PATCH", "/v1/tenant") in api.calls

    for who in ("owner", "admin", "developer", "member"):
        resp = start(org, agent["id"], "after the policy", who=who)
        assert refusal(resp) == (403, "agents_disabled_by_policy"), who
    # The viewer is still stopped earlier, by authorization.
    assert forbidden(start(org, agent["id"], "after the policy", who="viewer"))
    assert len(held) == 1  # nothing was queued after the switch
    # A run queued before the switch is refused when a worker picks it up: no model call.
    assert run_directly(client, org, queued.json()["id"]) == {
        "status": "failed",
        "reason": "agents_disabled_by_policy",
    }

    # Unweakened elsewhere: another workspace on the same API runs agents as before.
    theirs = make_agent(other, who="admin")
    assert start(other, theirs["id"], "anything?", who="member").status_code == 202
    assert other.get("/v1/tenant", "owner").json()["settings"].get("agents_enabled") is None
    # And here, once the owner lifts the policy.
    lifted = org.patch("/v1/tenant", "owner", json={"settings": {"agents_enabled": True}})
    assert lifted.status_code == 200
    assert start(org, agent["id"], "lifted", who="member").status_code == 202


def test_the_policy_refusal_does_not_depend_on_the_model(
    client: Any, seed: ModuleType, org: Org, held: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four cases of {policy on, off} x {model there, missing}: the code names the real reason."""
    agents = client.app.state.agents
    agent = make_agent(org, who="admin")

    def attempt() -> tuple[int, str | None]:
        resp = start(org, agent["id"], "anything?", who="member")
        return (resp.status_code, None) if resp.status_code == 202 else refusal(resp)

    # No policy, model there: runs. No policy, model missing: refused for the model.
    assert attempt() == (202, None)
    with monkeypatch.context() as patch:
        patch.setattr(agents, "default_model", None)
        assert not model_is_available(client)
        assert attempt() == (409, MODEL_UNAVAILABLE)

    apply_demo_policy(seed, org)
    # Policy, model there: refused by the policy. Policy, model missing: still by the policy.
    assert model_is_available(client)
    assert attempt() == (403, "agents_disabled_by_policy")
    with monkeypatch.context() as patch:
        patch.setattr(agents, "default_model", None)
        assert attempt() == (403, "agents_disabled_by_policy")
    assert len(held) == 1  # only the first attempt was ever queued


def test_the_demo_policy_refuses_tools_for_every_role(
    seed: ModuleType, org: Org, other: Org, mcp: FakeMCPServer, held: list[uuid.UUID]
) -> None:
    registered = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "search"})
    assert registered.status_code == 201  # control
    tool = registered.json()
    agent = make_agent(org, template="tool_loop", config={"tools": [tool["ref"]]})
    # Lift the agent switch again after seeding, so that only the tool switch is under test.
    apply_demo_policy(seed, org)
    org.patch(
        "/v1/tenant", "owner", json={"settings": {"agents_enabled": True, "tools_enabled": False}}
    )

    for who in ("owner", "admin", "developer"):
        resp = org.post("/v1/tools", who, json={"server": "wiki", "tool": "delete_page"})
        assert refusal(resp) == (403, "tools_disabled_by_policy"), who
    listed = org.get("/v1/tools", "member").json()["items"]
    assert [t["unusable_reason"] for t in listed] == ["tools_disabled_by_policy"]
    # An agent that names the registered tool cannot start, so the tool is never executed.
    resp = start(org, agent["id"], "Which VPN client?", who="member")
    assert refusal(resp) == (409, "agent_tool_unavailable")
    assert held == []
    assert mcp.calls == []
    assert mcp.executions == []

    # Unweakened elsewhere: another workspace registers and uses tools as before.
    theirs = other.post("/v1/tools", "developer", json={"server": "wiki", "tool": "search"})
    assert theirs.status_code == 201, theirs.text
    assert other.get("/v1/tools", "member").json()["items"][0]["unusable_reason"] is None


def test_seeding_the_policy_is_idempotent_and_keeps_other_settings(
    seed: ModuleType, org: Org
) -> None:
    kept = org.patch(
        "/v1/tenant", "owner", json={"settings": {"external_inference_enabled": False}}
    )
    assert kept.status_code == 200
    first = apply_demo_policy(seed, org)
    second = apply_demo_policy(seed, org)
    assert [m for m, _ in first.calls].count("PATCH") == 1
    assert [m for m, _ in second.calls].count("PATCH") == 0  # already off: nothing is written
    settings = org.get("/v1/tenant", "owner").json()["settings"]
    assert settings == {
        "external_inference_enabled": False,
        "agents_enabled": False,
        "tools_enabled": False,
    }
