# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Milestone 4: governance and data-lifecycle regressions.

Real PostgreSQL (``nexus_app``, forced RLS, the guard triggers), Redis, RabbitMQ, Qdrant, SeaweedFS
and the in-process workers; the offline fake model provider; the in-memory MCP server.

* A-1 an expired approval ends its run and its earlier tool results leave with it.
* E-1 stored citations say when their source was deleted, quarantined or is not visible.
* E-2 every event of an approved call names its approval.
* T-1 every ``nexus_app`` policy on a table with ``tenant_id`` names the tenant (catalog).
* T-2 an agent task naming another tenant's run finds nothing and changes nothing.
* T-3 approval decisions and conversation deletion leave their audit rows.
* T-4 retrieval that starts after a delete never returns the deleted document.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
import uuid
from typing import Any

import pytest
from celery import Celery

from nexus.modules.approvals import repository as approval_repo
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.tasks.agents import RESUME_TASK, RUN_TASK
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import superuser
from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    events_of,
    held,
    make_agent,
    run_directly,
    start,
    task_context,
    worker,
)
from tests.integration.test_approvals import (  # noqa: F401 - shared fixtures and helpers
    DELETE,
    execute,
    mcp,
    paused_run,
    reply,
    resumed,
    runner,
)
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    PLAN,
    _release_result_subscriptions,
    answer,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)

ANSWER = "The launch moves to the ninth of March [S1]."
NOTICE = "## Supplier notice\n\nThe supplier closes its depot on Fridays from April onwards.\n"


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(
        client, with_roles=("owner", "admin", "developer", "member", "approver", "viewer")
    )


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "member"))


def _approval(client: Any, org: Org, approval_id: str) -> Any:
    db = client.app.state.agents.db

    async def go() -> Any:
        async with db.scoped(task_context(org)) as session:
            return await approval_repo.lock(session, uuid.UUID(approval_id))

    return client.portal.call(go)


def _audit(org: Org, action: str) -> list[dict[str, Any]]:
    resp = org.get("/v1/audit-log", "owner", params={"action": action})
    assert resp.status_code == 200, resp.text
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


# ================================================================== A-1


def test_an_expired_approval_ends_its_run_and_clears_earlier_tool_results(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID]
) -> None:
    """The run executes one approved call (its result is kept while the run lives), asks for a
    second approval, and that one expires. Before the fix the first result's text stayed in
    approval_requests.outcome_result for good."""
    mcp.handlers["delete_page"] = lambda _args: ("Deleted the page 'Old VPN' (receipt 42).", False)
    run_id, first = paused_run(client, org, mcp)
    assert org.post(f"/v1/approvals/{first}/approve", "approver", json={}).status_code == 200
    # The run continues: the approved call runs, then the model asks for the tool again, and
    # the second request expires one second later.
    result = execute(client, org, runner(client, mcp, FakeProvider([reply(DELETE)]), ttl=1), run_id)
    assert result["status"] == "awaiting_approval", result
    kept = _approval(client, org, first)
    assert (kept.outcome, kept.outcome_result) == (
        "succeeded",
        "Deleted the page 'Old VPN' (receipt 42).",
    )  # held while the run lives (migration 0027)
    time.sleep(1.5)
    org.get("/v1/approvals", "approver")  # expiry is applied when requests are listed
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert (run["status"], run["error_code"]) == ("timed_out", "approval_expired")
    cleared = _approval(client, org, first)
    assert cleared.outcome == "succeeded"  # the outcome stays: it is the accountability record
    assert cleared.outcome_result is None  # the text left with the run
    assert _approval(client, org, result["approval_id"]).status == "expired"


# ================================================================== E-1


def _citations(run: dict[str, Any]) -> dict[str, str]:
    return {c["document_id"]: c["availability"] for c in run["output"]["citations"]}


def test_run_citations_say_when_their_source_was_deleted_or_quarantined(
    client: Any, org: Org, other: Org, held: list[uuid.UUID]
) -> None:
    plan = ready(org, PLAN)
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    run_directly(client, org, run["id"], FakeProvider([reply(ANSWER)]))
    body = org.get(f"/v1/agent-runs/{run['id']}", "member").json()
    assert body["status"] == "succeeded", body
    assert _citations(body) == {plan: "available"}

    assert (
        org.post(
            f"/v1/documents/{plan}/trust", "owner", json={"decision": "quarantine"}
        ).status_code
        == 200
    )
    assert _citations(org.get(f"/v1/agent-runs/{run['id']}", "member").json()) == {
        plan: "quarantined"
    }
    assert org.delete(f"/v1/documents/{plan}", "member").status_code == 204
    listed = org.get("/v1/agent-runs", "member").json()["items"]
    (mine,) = [r for r in listed if r["id"] == run["id"]]
    assert _citations(mine) == {plan: "deleted"}  # the list says it too
    events = org.get(f"/v1/agent-runs/{run['id']}/events", "member").json()
    assert _citations(events["run"]) == {plan: "deleted"}
    # The stored metadata is unchanged (the evidence record), only its state is added.
    (cited,) = body["output"]["citations"]
    assert cited["filename"] == "plan.md"
    # Another workspace cannot use the run to learn anything: it does not see the run at all.
    assert other.get(f"/v1/agent-runs/{run['id']}", "owner").status_code == 404


def test_conversation_citations_say_when_their_source_was_deleted(
    org: Org, fake: FakeProvider
) -> None:
    plan = ready(org, PLAN)
    conversation = org.post("/v1/conversations", "member", json={}).json()["id"]
    fake._script = [answer(ANSWER)]
    turn = org.post(
        f"/v1/conversations/{conversation}/messages", "member",
        json={"question": "When does the launch move?"},
    ).json()  # fmt: skip
    assert {c["availability"] for c in turn["answer"]["citations"]} == {"available"}

    def states() -> dict[str, str]:
        detail = org.get(f"/v1/conversations/{conversation}", "member").json()
        (answer_message,) = [m for m in detail["messages"] if m["role"] == "assistant"]
        return {c["document_id"]: c["availability"] for c in answer_message["citations"]}

    assert states() == {plan: "available"}
    assert org.delete(f"/v1/documents/{plan}", "member").status_code == 204
    assert states() == {plan: "deleted"}


# ================================================================== E-2


def test_every_event_of_an_approved_call_names_its_approval(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID]
) -> None:
    run_id, approval_id = paused_run(client, org, mcp)
    assert org.post(f"/v1/approvals/{approval_id}/approve", "approver", json={}).status_code == 200
    result = execute(
        client,
        org,
        runner(client, mcp, FakeProvider([reply('{"final": "INSUFFICIENT_EVIDENCE"}')])),
        run_id,
    )
    assert result["status"] == "succeeded", result
    events = events_of(org, run_id)
    (tool_event,) = [e for e in events if e["type"] == "tool_result"]
    assert tool_event["payload"]["approval_id"] == approval_id
    requested = [e for e in events if e["type"] == "approval_requested"]
    assert requested[0]["payload"]["approval_id"] == approval_id


# ================================================================== T-1


async def test_every_app_policy_on_a_tenant_table_names_the_tenant(
    migrated_postgres: PostgresInfo,
) -> None:
    """RLS being forced is not enough: a ``USING (true)`` policy for nexus_app on a tenant table
    would pass every other catalog check. Each permissive nexus_app policy on a table that has a
    tenant_id column must reference nexus_ctx_tenant() in USING and in WITH CHECK."""
    async with superuser(migrated_postgres) as conn:
        rows = await conn.fetch(
            """
            SELECT c.relname AS table_name, p.polname AS policy, p.polpermissive AS permissive,
                   pg_get_expr(p.polqual, p.polrelid) AS using_expr,
                   pg_get_expr(p.polwithcheck, p.polrelid) AS check_expr
            FROM pg_policy p
            JOIN pg_class c ON c.oid = p.polrelid
            WHERE c.relnamespace = 'public'::regnamespace
              AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid
                          AND a.attname = 'tenant_id' AND NOT a.attisdropped)
              AND (0 = ANY (p.polroles)
                   OR (SELECT oid FROM pg_roles WHERE rolname = 'nexus_app') = ANY (p.polroles))
            """
        )
    assert rows, "no nexus_app policy found on tenant tables"
    unscoped = [
        (r["table_name"], r["policy"])
        for r in rows
        if r["permissive"]
        and any(
            expr is not None and "nexus_ctx_tenant()" not in expr
            for expr in (r["using_expr"], r["check_expr"])
        )
    ]
    assert unscoped == [], unscoped
    tables = {r["table_name"] for r in rows}
    expected = {
        "documents", "document_chunks", "agent_runs", "approval_requests", "conversations",
        "conversation_messages", "eval_results", "audit_log",
    }  # fmt: skip
    assert expected <= tables, sorted(expected - tables)


# ================================================================== T-2


@pytest.mark.parametrize("task", [RUN_TASK, RESUME_TASK])
def test_an_agent_task_naming_another_tenants_run_finds_nothing(
    org: Org, other: Org, worker: Any, worker_app: Celery, held: list[uuid.UUID], task: str
) -> None:
    agent = make_agent(org)
    run = start(org, agent["id"], "When does the launch move?").json()
    before = org.get(f"/v1/agent-runs/{run['id']}", "member").json()
    # A forged message in the other workspace's name (as anyone with broker access could send).
    result = worker_app.send_task(
        task,
        kwargs={"tenant_id": str(other.tenant_id), "run_id": run["id"],
                "idempotency_key": f"forged:{uuid.uuid4().hex}"},
    ).get(timeout=60)  # fmt: skip
    assert result == {"status": "skipped", "reason": "not_found"}
    after = org.get(f"/v1/agent-runs/{run['id']}", "member").json()
    assert (after["status"], after["started_at"]) == (before["status"], before["started_at"])
    assert events_of(org, run["id"]) == []


# ================================================================== T-3


def test_approval_decisions_and_conversation_deletion_are_audited(
    client: Any, org: Org, mcp: FakeMCPServer, resumed: list[Any], held: list[uuid.UUID]
) -> None:
    _, approved = paused_run(client, org, mcp)
    assert (
        org.post(f"/v1/approvals/{approved}/approve", "approver", json={"note": "ok"}).status_code
        == 200
    )
    _, rejected = paused_run(client, org, mcp)
    assert org.post(f"/v1/approvals/{rejected}/reject", "approver", json={}).status_code == 200
    assert [
        e["outcome"] for e in _audit(org, "approval.approved") if e["resource_id"] == approved
    ] == ["success"]
    assert [
        e["outcome"] for e in _audit(org, "approval.rejected") if e["resource_id"] == rejected
    ] == ["success"]

    conversation = org.post("/v1/conversations", "member", json={}).json()["id"]
    assert org.delete(f"/v1/conversations/{conversation}", "member").status_code == 204
    rows = [e for e in _audit(org, "conversation.deleted") if e["resource_id"] == conversation]
    assert len(rows) == 1
    assert rows[0]["resource_type"] == "conversation"


# ================================================================== T-4


def test_retrieval_after_a_delete_never_returns_the_document(org: Org, fake: FakeProvider) -> None:
    """Queries run continuously while the document is deleted. Any query that starts after the
    delete has returned must not see it; queries already running may (they read before)."""
    plan = ready(org, PLAN)
    ready(org, NOTICE, name="notice.md")
    deleted_at: list[float] = []
    stop = threading.Event()

    def query() -> list[tuple[float, set[str]]]:
        seen: list[tuple[float, set[str]]] = []
        while not stop.is_set():
            started = time.monotonic()
            resp = org.post(
                "/v1/rag/query", "member",
                json={"question": "When does the launch move?", "mode": "retrieve"},
            )  # fmt: skip
            assert resp.status_code == 200, resp.text
            seen.append((started, {c["document_id"] for c in resp.json()["citations"]}))
        return seen

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(query) for _ in range(4)]
        time.sleep(1.0)
        assert org.delete(f"/v1/documents/{plan}", "member").status_code == 204
        deleted_at.append(time.monotonic())
        time.sleep(2.0)
        stop.set()
        outcomes = [item for f in futures for item in f.result()]
    before = [docs for started, docs in outcomes if started < deleted_at[0]]
    after = [docs for started, docs in outcomes if started > deleted_at[0]]
    assert any(plan in docs for docs in before), "the document was retrievable before"
    assert after, "no query ran after the delete"
    assert all(plan not in docs for docs in after), "a query after the delete saw the document"
