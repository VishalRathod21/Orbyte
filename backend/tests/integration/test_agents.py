# ruff: noqa: F811 - pytest fixtures imported from the shared RAG API test module
"""Agents end to end (migration 0023, ADR-0044).

Real PostgreSQL (``nexus_app``, forced RLS), RabbitMQ, Redis, SeaweedFS, Qdrant and the
in-process worker; deterministic fake embeddings; the offline ``fake`` model provider, scripted
per test. The end-to-end tests publish through the API and let the worker run the task under
``task.agent_run``. Lifecycle tests that need a run to stay queued replace the API's dispatcher
and drive the runner directly on the API's event loop.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

import nexus.tasks.agents as agent_tasks
import nexus.tasks.documents as document_tasks
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext
from nexus.modules.agents import repository as agent_repo
from nexus.modules.agents.runner import AgentRunner, RunnerSettings
from nexus.modules.gateway.providers.base import ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.service import build_gateway_service
from nexus.tasks.base import worker_container as base_worker_container
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import app_connection, set_ctx, superuser
from tests.integration.mgmt_support import Org, key_headers, new_org
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    MODELS_TOML,
    PLAN,
    _release_result_subscriptions,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)

RUN_STATES = ("succeeded", "failed", "timed_out", "cancelled")


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "member"))


def reply(text: str) -> ProviderResult:
    return ProviderResult(text, "stop", 60, 9, provider_request_id="fake-agent")


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The in-process worker's agent runs: the test's models file and a scripted provider."""
    routes = tmp_path / "worker-models.toml"
    routes.write_text(MODELS_TOML, encoding="utf-8")
    state: dict[str, Any] = {"provider": FakeProvider(), "container": None, "containers": {}}
    real_container = base_worker_container
    real_gateway = build_gateway_service

    class _Container:
        def __init__(self, real: Any, settings: Any) -> None:
            self._real = real
            self.settings = settings

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    async def container() -> Any:
        # One per event loop, like the real worker_container: a Celery retry with a countdown
        # can run on another worker thread, hence another loop (F1 recovery tests retry).
        loop = id(asyncio.get_running_loop())
        if state["containers"].get(loop) is None:
            real = await real_container()
            settings = real.settings.model_copy(
                update={"llm_models_file": routes, "llm_groq_api_key": None,
                        "rag_model_alias": "echo"}
            )  # fmt: skip
            state["containers"][loop] = _Container(real, settings)
        state["container"] = state["containers"][loop]
        return state["container"]

    def gateway(settings: Any, db: Any, redis: Any = None) -> Any:
        service = real_gateway(settings, db, redis)
        service.providers["fake"] = state["provider"]
        return service

    monkeypatch.setattr(agent_tasks, "worker_container", container)
    monkeypatch.setattr(document_tasks, "build_gateway_service", gateway)
    monkeypatch.setattr(document_tasks, "_gateways", {})
    monkeypatch.setattr(agent_tasks, "_runners", {})

    def script(*steps: Any) -> FakeProvider:
        state["provider"] = FakeProvider(list(steps))
        monkeypatch.setattr(document_tasks, "_gateways", {})
        monkeypatch.setattr(agent_tasks, "_runners", {})
        return state["provider"]  # type: ignore[no-any-return]

    return SimpleNamespace(state=state, script=script, routes=routes)


@pytest.fixture
def held(client: Any) -> list[uuid.UUID]:
    """Replace the API's dispatcher: runs stay queued, and the published ids are recorded."""
    published: list[uuid.UUID] = []

    async def dispatch(_: Any, run_id: uuid.UUID) -> None:
        published.append(run_id)

    client.app.state.agents._dispatch = dispatch
    return published


# ================================================================== helpers


def make_agent(org: Org, who: str = "admin", **body: Any) -> dict[str, Any]:
    payload = {"name": f"agent-{uuid.uuid4().hex[:8]}", "template": "rag_qa", **body}
    resp = org.post("/v1/agents", who, json=payload)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def start(org: Org, agent: str, text: str, who: str = "member", key: str | None = None) -> Any:
    headers = {"Idempotency-Key": key} if key else {}
    return org.client.post(
        f"/v1/agents/{agent}/runs", json={"input": text}, headers={**org._h(who), **headers}
    )


def wait_run(org: Org, run_id: str, who: str = "member", timeout: float = 60) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body: dict[str, Any] = org.get(f"/v1/agent-runs/{run_id}", who).json()
        if body["status"] in RUN_STATES:
            return body
        time.sleep(0.2)
    raise AssertionError(f"run {run_id} did not finish")


def events_of(org: Org, run_id: str, who: str = "member") -> list[dict[str, Any]]:
    resp = org.get(f"/v1/agent-runs/{run_id}/events", who)
    assert resp.status_code == 200, resp.text
    found: list[dict[str, Any]] = resp.json()["events"]
    return found


def task_context(org: Org) -> TenantContext:
    return TenantContext(
        org.tenant_id, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_AGENT_RUN
    )


def run_directly(client: Any, org: Org, run_id: str, provider: FakeProvider | None = None) -> Any:
    """Execute a run with the API's own gateway, retriever and database, as the task would."""
    app = client.app
    if provider is not None:
        app.state.gateway.providers["fake"] = provider
    runner = AgentRunner(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=True, lexical=True,
                       temperature=None),
    )  # fmt: skip
    db = app.state.agents.db
    ctx = task_context(org)

    async def go() -> Any:
        return await runner.run(lambda: db.scoped(ctx), ctx, uuid.UUID(run_id))

    return client.portal.call(go)


async def rows(pg: PostgresInfo, sql: str, *args: Any) -> list[dict[str, Any]]:
    async with superuser(pg) as su:
        return [dict(r) for r in await su.fetch(sql, *args)]


# ================================================================== end to end (real worker)


async def test_a_rag_qa_run_answers_with_citations_through_the_worker(
    org: Org, worker: Any, migrated_postgres: PostgresInfo
) -> None:
    document = ready(org, PLAN)
    worker.script(reply("The launch moves to the ninth of March [S1]."))
    agent = make_agent(org, description="Answers launch questions")
    assert (agent["version"], agent["enabled"], agent["config"]["max_steps"]) == (1, True, 8)

    resp = start(org, agent["id"], "When does the launch move?")
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "queued"
    assert resp.headers["Location"] == f"/v1/agent-runs/{resp.json()['id']}"
    run = wait_run(org, resp.json()["id"])

    assert run["status"] == "succeeded", run
    assert run["error_code"] is None
    assert run["output"]["status"] == "answered"
    assert run["output"]["answer"] == "The launch moves to the ninth of March [S1]."
    cited = [c for c in run["output"]["citations"] if c["cited"]]
    assert [c["document_id"] for c in cited] == [document]
    assert cited[0]["document_url"] == f"/v1/documents/{document}"
    assert "content" not in cited[0]  # metadata only, never passage text
    assert run["step_count"] == 2
    assert run["started_at"]
    assert run["finished_at"]
    assert run["deadline_at"]

    kinds = [e["type"] for e in events_of(org, run["id"])]
    assert kinds == ["started", "retrieved", "step", "answered", "step", "finished"]
    seqs = [e["seq"] for e in events_of(org, run["id"])]
    assert seqs == list(range(1, len(seqs) + 1))
    assert "launch" not in json.dumps(events_of(org, run["id"])).lower()

    usage = await rows(
        migrated_postgres,
        "SELECT actor_type, purpose, user_id, external, status FROM llm_usage_events "
        "WHERE tenant_id = $1",
        org.tenant_id,
    )
    assert usage == [{"actor_type": "task", "purpose": "task.agent_run", "user_id": None,
                      "external": False, "status": "succeeded"}]  # fmt: skip
    stored = await rows(
        migrated_postgres, "SELECT checkpoint FROM agent_runs WHERE id = $1", uuid.UUID(run["id"])
    )
    assert stored == [{"checkpoint": None}]  # passage text is not kept after the run
    actions = [
        r["action"]
        for r in await rows(
            migrated_postgres,
            "SELECT action FROM audit_log WHERE tenant_id = $1 ORDER BY created_at",
            org.tenant_id,
        )
    ]
    assert "agent.created" in actions
    assert "agent.run_started" in actions


def test_a_tool_loop_run_searches_and_answers(org: Org, worker: Any) -> None:
    ready(org, PLAN)
    provider = worker.script(
        reply('{"tool": "search_documents", "arguments": {"query": "quarterly revenue regions"}}'),
        reply('{"final": "Revenue grew in every region [S1]."}'),
    )
    agent = make_agent(
        org, template="tool_loop", config={"tools": ["search_documents"], "max_tool_calls": 2}
    )
    run = wait_run(org, start(org, agent["id"], "How did revenue develop?").json()["id"])
    assert run["status"] == "succeeded", run
    assert run["tool_calls"] == 1
    assert run["output"]["status"] == "answered"
    assert any(c["cited"] for c in run["output"]["citations"])
    kinds = [e["type"] for e in events_of(org, run["id"]) if e["type"] != "step"]
    assert kinds == ["started", "tool_result", "answered", "finished"]
    assert len(provider.calls) == 2


def test_a_model_that_breaks_the_protocol_fails_the_run(org: Org, worker: Any) -> None:
    ready(org, PLAN)
    worker.script(reply("I will just chat instead."), reply("Still not JSON."))
    agent = make_agent(org, template="tool_loop", config={"tools": ["search_documents"]})
    run = wait_run(org, start(org, agent["id"], "Revenue?").json()["id"])
    assert (run["status"], run["error_code"]) == ("failed", "model_protocol_error")
    assert run["output"] is None


def test_the_worker_refuses_an_agent_whose_model_it_does_not_have(org: Org, worker: Any) -> None:
    ready(org, PLAN)
    agent = make_agent(org)
    # The worker's models file lacks the alias the API accepted (a deployment mismatch).
    worker.routes.write_text(MODELS_TOML.replace('alias = "echo"', 'alias = "other"'), "utf-8")
    provider = worker.script()
    run = wait_run(org, start(org, agent["id"], "When does the launch move?").json()["id"])
    assert (run["status"], run["error_code"]) == ("failed", "agent_model_unavailable")
    assert provider.calls == []  # nothing was sent anywhere


# ================================================================== permissions and privacy


def test_who_may_manage_run_and_read(org: Org, held: list[uuid.UUID]) -> None:
    assert (
        org.post("/v1/agents", "member", json={"name": "x", "template": "rag_qa"}).status_code
        == 403
    )
    assert (
        org.post("/v1/agents", "viewer", json={"name": "x", "template": "rag_qa"}).status_code
        == 403
    )
    agent = make_agent(org, "owner")
    assert (
        org.patch(f"/v1/agents/{agent['id']}", "member", json={"enabled": False}).status_code == 403
    )
    listed = org.get("/v1/agents", "viewer").json()
    assert [a["id"] for a in listed["items"]] == [agent["id"]]
    assert listed["templates"] == ["rag_qa", "tool_loop"]
    assert start(org, agent["id"], "anything?", "viewer").status_code == 403  # no agents:run
    assert start(org, agent["id"], "anything?", "member").status_code == 202
    assert len(held) == 1


def test_a_run_is_visible_to_its_creator_and_managers_only(
    org: Org, other: Org, held: list[uuid.UUID]
) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    for who in ("member", "admin", "owner"):
        assert org.get(f"/v1/agent-runs/{run['id']}", who).status_code == 200, who
    assert org.get(f"/v1/agent-runs/{run['id']}", "viewer").status_code == 404
    assert org.get(f"/v1/agent-runs/{run['id']}/events", "viewer").status_code == 404
    assert org.post(f"/v1/agent-runs/{run['id']}/cancel", "viewer").status_code == 404
    assert org.get("/v1/agent-runs", "viewer").json()["items"] == []
    assert [r["id"] for r in org.get("/v1/agent-runs", "admin").json()["items"]] == [run["id"]]
    # Another workspace sees neither the agent nor the run.
    assert other.get(f"/v1/agents/{agent['id']}", "owner").status_code == 404
    assert other.get(f"/v1/agent-runs/{run['id']}", "owner").status_code == 404
    assert start(other, agent["id"], "x?", "member").status_code == 404


def test_api_keys_cannot_use_agents(org: Org) -> None:
    key = key_headers(org.api_key("member", name="bot")["secret"])
    assert org.get("/v1/agents", key).status_code == 403
    assert org.get("/v1/agent-runs", key).status_code == 403


# ================================================================== definitions


def test_definitions_are_validated(org: Org) -> None:
    bad_bodies = [
        {"name": "", "template": "rag_qa"},
        {"name": "two\nlines", "template": "rag_qa"},
        {"name": "x", "template": "shell"},
        {"name": "x", "template": "rag_qa", "extra": 1},
    ]
    for body in bad_bodies:
        assert org.post("/v1/agents", "admin", json=body).status_code == 422, body
    bad_configs = [
        ("rag_qa", {"tools": ["search_documents"]}),
        ("tool_loop", {}),
        ("tool_loop", {"tools": ["run_shell"]}),
        ("rag_qa", {"max_steps": 99}),
        ("rag_qa", {"timeout_seconds": 5000}),
        ("rag_qa", {"surprise": True}),
    ]
    for template, config in bad_configs:
        resp = org.post("/v1/agents", "admin", json={"name": "x", "template": template,
                                                      "config": config})  # fmt: skip
        assert (resp.status_code, resp.json()["code"]) == (422, "invalid_agent_config"), config


def test_only_local_standard_models_can_run_agents(org: Org) -> None:
    for model in ("fast", "quality", "missing"):  # external, quality tier, unknown
        resp = org.post(
            "/v1/agents", "admin",
            json={"name": f"m-{model}", "template": "rag_qa", "config": {"model": model}},
        )  # fmt: skip
        assert (resp.status_code, resp.json()["code"]) == (409, "agent_model_unavailable"), model


def test_names_are_unique_and_updates_bump_the_version(org: Org) -> None:
    agent = make_agent(org, name="Launch helper")
    dup = org.post("/v1/agents", "admin", json={"name": "Launch helper", "template": "rag_qa"})
    assert (dup.status_code, dup.json()["code"]) == (409, "agent_name_taken")
    changed = org.patch(
        f"/v1/agents/{agent['id']}", "admin", json={"config": {"max_steps": 3}, "description": "d"}
    ).json()
    assert (changed["version"], changed["config"]["max_steps"], changed["description"]) == (
        2, 3, "d",
    )  # fmt: skip
    assert (
        org.patch(f"/v1/agents/{agent['id']}", "admin", json={"template": "tool_loop"}).status_code
        == 422
    )


def test_a_disabled_agent_cannot_start(org: Org, held: list[uuid.UUID]) -> None:
    agent = make_agent(org)
    org.patch(f"/v1/agents/{agent['id']}", "admin", json={"enabled": False})
    resp = start(org, agent["id"], "anything?")
    assert (resp.status_code, resp.json()["code"]) == (409, "agent_disabled")
    assert held == []


# ================================================================== starting runs


def test_an_idempotency_key_returns_the_same_run(org: Org, held: list[uuid.UUID]) -> None:
    agent = make_agent(org)
    first = start(org, agent["id"], "When does the launch move?", key="req-1")
    again = start(org, agent["id"], "When does the launch move?", key="req-1")
    assert (first.status_code, again.status_code) == (202, 200)
    assert first.json()["id"] == again.json()["id"]
    assert len(held) == 2  # still queued: published again, claimed once by the worker
    other_input = start(org, agent["id"], "Something else?", key="req-1")
    assert (other_input.status_code, other_input.json()["code"]) == (409, "idempotency_key_reused")
    bad = start(org, agent["id"], "x?", key="has spaces")
    assert bad.status_code == 422


def test_the_active_run_limit(client: Any, org: Org, held: list[uuid.UUID]) -> None:
    client.app.state.agents.max_active_runs = 2
    agent = make_agent(org)
    assert start(org, agent["id"], "one?").status_code == 202
    second = start(org, agent["id"], "two?").json()
    third = start(org, agent["id"], "three?")
    assert (third.status_code, third.json()["code"]) == (429, "agent_run_limit")
    assert third.headers["Retry-After"] == "30"
    org.post(f"/v1/agent-runs/{second['id']}/cancel", "member")
    assert start(org, agent["id"], "three?").status_code == 202


def test_runs_need_document_search(client: Any, org: Org, held: list[uuid.UUID]) -> None:
    agent = make_agent(org)
    client.app.state.agents.retrieval_available = False
    resp = start(org, agent["id"], "anything?")
    assert (resp.status_code, resp.json()["code"]) == (503, "agents_unavailable")


def test_an_enqueue_failure_is_reported_and_the_run_can_be_retried(client: Any, org: Org) -> None:
    agent = make_agent(org)

    async def broken(_: Any, __: uuid.UUID) -> None:
        raise ConnectionError("broker down")

    client.app.state.agents._dispatch = broken
    resp = start(org, agent["id"], "anything?", key="retry-me")
    assert (resp.status_code, resp.json()["code"]) == (503, "agent_run_enqueue_failed")
    published: list[uuid.UUID] = []

    async def works(_: Any, run_id: uuid.UUID) -> None:
        published.append(run_id)

    client.app.state.agents._dispatch = works
    again = start(org, agent["id"], "anything?", key="retry-me")
    assert again.status_code == 200
    assert again.json()["status"] == "queued"
    assert published == [uuid.UUID(again.json()["id"])]


# ================================================================== lifecycle (runner driven)


def test_cancelling_a_queued_run_ends_it(client: Any, org: Org, held: list[uuid.UUID]) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "anything?").json()
    cancelled = org.post(f"/v1/agent-runs/{run['id']}/cancel", "member").json()
    assert (cancelled["status"], cancelled["cancel_requested"]) == ("cancelled", True)
    assert org.post(f"/v1/agent-runs/{run['id']}/cancel", "member").json()["status"] == "cancelled"
    # A late delivery of the task changes nothing.
    assert run_directly(client, org, run["id"]) == {"status": "skipped", "reason": "cancelled"}
    assert [e["type"] for e in events_of(org, run["id"])] == ["finished"]


def test_a_run_stops_before_its_next_step_when_cancelled(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    ready(org, PLAN)
    agent = make_agent(org, template="tool_loop", config={"tools": ["search_documents"]})
    run = start(org, agent["id"], "How did revenue develop?").json()
    run_id = uuid.UUID(run["id"])
    db = client.app.state.agents.db
    member = TenantContext(org.tenant_id, user_id=org.accounts["member"].user_id)

    class CancelWhileThinking(FakeProvider):
        async def complete(self, request: Any, *, time_left: float) -> ProviderResult:
            # The member cancels while the model is choosing its tool (same rows the API writes).
            async with db.scoped(member) as session:
                await agent_repo.request_cancel(session, run_id)
            return await super().complete(request, time_left=time_left)

    provider = CancelWhileThinking(
        [reply('{"tool": "search_documents", "arguments": {"query": "revenue"}}')]
    )
    result = run_directly(client, org, run["id"], provider)
    assert result == {"status": "cancelled", "error_code": None}
    body = org.get(f"/v1/agent-runs/{run['id']}", "member").json()
    assert (body["status"], body["step_count"], body["tool_calls"]) == ("cancelled", 1, 0)
    assert len(provider.calls) == 1  # the tool was never executed


def test_a_crashed_run_resumes_from_its_checkpoint(
    client: Any, org: Org, held: list[uuid.UUID], migrated_postgres: PostgresInfo
) -> None:
    ready(org, PLAN)
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    provider = FakeProvider([reply("It moves to the ninth of March [S1].")])
    app = client.app
    app.state.gateway.providers["fake"] = provider
    runner = AgentRunner(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=True, lexical=True,
                       temperature=None),
    )  # fmt: skip
    db = app.state.agents.db
    ctx = task_context(org)
    run_id = uuid.UUID(run["id"])

    async def crash_after_claim() -> Any:
        # The first delivery claims the run and dies before any step.
        return await runner._claim(lambda: db.scoped(ctx), run_id)

    claimed = client.portal.call(crash_after_claim)
    assert isinstance(claimed, tuple)
    assert org.get(f"/v1/agent-runs/{run['id']}", "member").json()["status"] == "running"
    # The message is delivered again: the run continues from the checkpoint, with one model call.
    assert run_directly(client, org, run["id"]) == {"status": "succeeded", "error_code": None}
    done = org.get(f"/v1/agent-runs/{run['id']}", "member").json()
    assert done["output"]["status"] == "answered"
    assert len(provider.calls) == 1
    assert [e["type"] for e in events_of(org, run["id"])].count("started") == 1


async def test_a_run_past_its_deadline_times_out(
    client: Any, org: Org, held: list[uuid.UUID], migrated_postgres: PostgresInfo
) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    run_id = uuid.UUID(run["id"])
    app = client.app
    runner = AgentRunner(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=False, lexical=False,
                       temperature=None),
    )  # fmt: skip
    db = app.state.agents.db
    ctx = task_context(org)

    async def claim() -> Any:
        return await runner._claim(lambda: db.scoped(ctx), run_id)

    client.portal.call(claim)
    async with superuser(migrated_postgres) as su:
        await su.execute(
            "UPDATE agent_runs SET deadline_at = now() - interval '1 second' WHERE id = $1", run_id
        )
    assert run_directly(client, org, run["id"]) == {"status": "timed_out", "error_code": "deadline"}


async def test_an_agent_changed_after_the_request_fails_the_run(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "anything?").json()
    org.patch(f"/v1/agents/{agent['id']}", "admin", json={"config": {"max_steps": 2}})
    assert run_directly(client, org, run["id"]) == {"status": "failed", "reason": "agent_changed"}
    body = org.get(f"/v1/agent-runs/{run['id']}", "member").json()
    assert (body["status"], body["error_code"]) == ("failed", "agent_changed")


async def test_a_stale_running_run_is_cancelled_at_once(
    client: Any, org: Org, held: list[uuid.UUID], migrated_postgres: PostgresInfo
) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "anything?").json()
    run_id = uuid.UUID(run["id"])
    app = client.app
    runner = AgentRunner(
        app.state.gateway, app.state.retriever,
        RunnerSettings(default_model="echo", min_score=0.0, second_hop=False, lexical=False,
                       temperature=None),
    )  # fmt: skip
    db = app.state.agents.db
    ctx = task_context(org)

    async def claim() -> Any:
        return await runner._claim(lambda: db.scoped(ctx), run_id)

    client.portal.call(claim)
    async with superuser(migrated_postgres) as su:
        await su.execute(
            "UPDATE agent_runs SET heartbeat_at = now() - interval '10 minutes' WHERE id = $1",
            run_id,
        )
    body = org.post(f"/v1/agent-runs/{run['id']}/cancel", "member").json()
    assert body["status"] == "cancelled"


def test_the_event_stream_ends_with_the_final_run(
    client: Any, org: Org, held: list[uuid.UUID]
) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "anything?").json()
    org.post(f"/v1/agent-runs/{run['id']}/cancel", "member")
    resp = org.client.get(
        f"/v1/agent-runs/{run['id']}/events",
        headers={**org._h("member"), "Accept": "text/event-stream"},
    )
    assert resp.status_code == 200
    blocks = [b for b in resp.text.strip().split("\n\n") if b]
    names = [dict(line.split(": ", 1) for line in b.splitlines())["event"] for b in blocks]
    assert names == ["finished", "end"]
    final = json.loads(dict(line.split(": ", 1) for line in blocks[-1].splitlines())["data"])
    assert final["status"] == "cancelled"


# ================================================================== database guarantees


async def _make_run(pg: PostgresInfo, org: Org) -> tuple[uuid.UUID, uuid.UUID]:
    agent_id, run_id = uuid.uuid4(), uuid.uuid4()
    user = org.accounts["owner"].user_id
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, org.tenant_id, user)
        await conn.execute(
            "INSERT INTO agents (id, tenant_id, name, template, config, created_by) "
            "VALUES ($1, $2, $3, 'rag_qa', '{}', $4)",
            agent_id, org.tenant_id, f"db-{agent_id.hex[:6]}", user,
        )  # fmt: skip
        await conn.execute(
            "INSERT INTO agent_runs (id, tenant_id, agent_id, agent_version, input, created_by) "
            "VALUES ($1, $2, $3, 1, 'q', $4)",
            run_id, org.tenant_id, agent_id, user,
        )  # fmt: skip
    return agent_id, run_id


async def _exec(pg: PostgresInfo, org: Org, sql: str, *args: Any) -> None:
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, org.tenant_id, org.accounts["owner"].user_id)
        await conn.execute(sql, *args)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE agent_runs SET status = 'succeeded' WHERE id = $1",  # queued -> succeeded
        "UPDATE agent_runs SET status = 'awaiting_approval' WHERE id = $1",
        "UPDATE agent_runs SET step_count = 3, status = 'running' WHERE id = $1",
    ],
)
async def test_the_database_refuses_invalid_starts(
    client: Any, org: Org, migrated_postgres: PostgresInfo, sql: str
) -> None:
    _, run_id = await _make_run(migrated_postgres, org)
    if "step_count" in sql:
        await _exec(
            migrated_postgres, org, "UPDATE agent_runs SET status = 'running' WHERE id = $1", run_id
        )
        await _exec(
            migrated_postgres, org, "UPDATE agent_runs SET step_count = 3 WHERE id = $1", run_id
        )
        sql = "UPDATE agent_runs SET step_count = 1 WHERE id = $1"  # counters only increase
    with pytest.raises(asyncpg.PostgresError):
        await _exec(migrated_postgres, org, sql, run_id)


async def test_a_finished_run_never_changes(
    client: Any, org: Org, migrated_postgres: PostgresInfo
) -> None:
    _, run_id = await _make_run(migrated_postgres, org)
    await _exec(
        migrated_postgres, org, "UPDATE agent_runs SET status = 'running' WHERE id = $1", run_id
    )
    await _exec(
        migrated_postgres, org,
        "UPDATE agent_runs SET status = 'failed', error_code = 'x' WHERE id = $1", run_id,
    )  # fmt: skip
    for sql in (
        "UPDATE agent_runs SET status = 'running' WHERE id = $1",
        "UPDATE agent_runs SET output = '{}' WHERE id = $1",
        "UPDATE agent_runs SET cancel_requested = true WHERE id = $1",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _exec(migrated_postgres, org, sql, run_id)
    found = await rows(
        migrated_postgres, "SELECT finished_at FROM agent_runs WHERE id = $1", run_id
    )
    assert found[0]["finished_at"] is not None


async def test_identity_cancel_and_events_are_protected(
    client: Any, org: Org, migrated_postgres: PostgresInfo
) -> None:
    agent_id, run_id = await _make_run(migrated_postgres, org)
    await _exec(
        migrated_postgres,
        org,
        "UPDATE agent_runs SET cancel_requested = true WHERE id = $1",
        run_id,
    )
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _exec(
            migrated_postgres,
            org,
            "UPDATE agent_runs SET cancel_requested = false WHERE id = $1",
            run_id,
        )
    # Columns outside the grant cannot be written at all.
    for sql in (
        "UPDATE agent_runs SET input = 'changed' WHERE id = $1",
        "UPDATE agent_runs SET created_by = created_by WHERE id = $1",
        "DELETE FROM agent_runs WHERE id = $1",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _exec(migrated_postgres, org, sql, run_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _exec(
            migrated_postgres,
            org,
            "UPDATE agents SET template = 'tool_loop' WHERE id = $1",
            agent_id,
        )
    # Events: sequence numbers from the database, append-only.
    for _ in range(3):
        await _exec(
            migrated_postgres, org,
            "INSERT INTO agent_run_events (id, tenant_id, run_id, type) "
            "VALUES (gen_random_uuid(), nexus_ctx_tenant(), $1, 'step')", run_id,
        )  # fmt: skip
    seqs = await rows(
        migrated_postgres, "SELECT seq FROM agent_run_events WHERE run_id = $1 ORDER BY seq", run_id
    )
    assert [r["seq"] for r in seqs] == [1, 2, 3]
    for sql in (
        "UPDATE agent_run_events SET payload = '{\"x\": 1}' WHERE run_id = $1",
        "DELETE FROM agent_run_events WHERE run_id = $1",
    ):
        with pytest.raises(asyncpg.PostgresError):
            await _exec(migrated_postgres, org, sql, run_id)


async def test_row_level_security_confines_agents_to_their_workspace(
    client: Any, org: Org, other: Org, migrated_postgres: PostgresInfo
) -> None:
    agent_id, run_id = await _make_run(migrated_postgres, org)
    async with app_connection(migrated_postgres) as conn, conn.transaction():
        await set_ctx(conn, other.tenant_id, other.accounts["owner"].user_id)
        assert await conn.fetch("SELECT id FROM agents WHERE id = $1", agent_id) == []
        assert await conn.fetch("SELECT id FROM agent_runs WHERE id = $1", run_id) == []
        updated = await conn.execute(
            "UPDATE agent_runs SET cancel_requested = true WHERE id = $1", run_id
        )
        assert updated == "UPDATE 0"
    # An event for another workspace's run: the run does not exist in this context.
    with pytest.raises(asyncpg.PostgresError):
        await _exec(
            migrated_postgres, other,
            "INSERT INTO agent_run_events (id, tenant_id, run_id, type) "
            "VALUES (gen_random_uuid(), nexus_ctx_tenant(), $1, 'step')", run_id,
        )  # fmt: skip
