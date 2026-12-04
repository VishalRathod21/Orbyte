# ruff: noqa: F811 - pytest fixtures imported from the shared agent, RAG and recovery test modules
"""Milestone 5: database tasks whose broker message was lost are recovered by the reconciler.

Real PostgreSQL (``nexus_app``, forced RLS; migration 0029), RabbitMQ, Redis, Qdrant and the
in-process worker. A lost message is reproduced exactly as it is left in production: the
database row exists (``queued``, ``running`` with a stale heartbeat, ``pending``, ...) and no
message is in the broker (the API's publish was held, failed, or the message vanished). Time is
moved by ageing the row's timestamps (superuser, triggers bypassed for that statement only), never
by changing the reconciler's thresholds.

The reconciler is driven candidate by candidate for the test's own workspace (``handle``), so
work left behind by other tests in the shared database is never re-published into this worker.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import redis
import redis.asyncio as aredis
from celery import Celery

from nexus.modules.approvals import repository as approval_repo
from nexus.modules.dispatch import repository as dispatch_repo
from nexus.modules.dispatch.recovery import (
    QueueDepth,
    RecoveryPolicy,
    Republish,
    TaskReconciler,
    platform_context,
    recovery_context,
)
from nexus.tasks.agents import RESUME_TASK, RUN_TASK
from nexus.tasks.dispatch import done_key, queue_depth, republish
from nexus.tasks.documents import INGEST_TASK
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import superuser
from tests.integration.mgmt_support import Org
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
from tests.integration.test_documents_ingestion import (  # noqa: F401
    WORKER_REDIS_DB,
    document,
    no_auto_publish,
    send,
    upload,
    wait_for_status,
    worker_app,
)
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    PLAN,
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    ready,
    upstream,
)
from tests.integration.test_task_recovery import (  # noqa: F401 - shared fixtures and helpers
    ANSWER,
    DELETE,
    claim_like_a_crashed_delivery,
    delete_agent,
    delete_calls,
    kinds,
    mcp,
    org,
    pending_approval,
    worker_redis,
)

FAST: dict[str, Any] = {"backoff": 0, "backoff_max": 0}  # no backoff (tests only)


# ================================================================== helpers


def sql(pg: PostgresInfo, statement: str, *args: Any) -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        async with superuser(pg) as conn:
            return [dict(r) for r in await conn.fetch(statement, *args)]

    return asyncio.run(go())


def age(pg: PostgresInfo, statement: str, *args: Any) -> None:
    """Move a row back in time (superuser; the guard triggers are bypassed for this only)."""

    async def go() -> None:
        async with superuser(pg) as conn, conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            await conn.execute(statement, *args)

    asyncio.run(go())


def candidates(client: Any, org: Org) -> list[dispatch_repo.Candidate]:
    async def go() -> list[dispatch_repo.Candidate]:
        async with client.app.state.agents.db.scoped(platform_context()) as session:
            return await dispatch_repo.scan(
                session, limit=1000, thresholds=RecoveryPolicy().thresholds()
            )

    return [c for c in client.portal.call(go) if c.tenant_id == org.tenant_id]


def candidate(client: Any, org: Org, kind: str, target: str) -> dispatch_repo.Candidate:
    found = [c for c in candidates(client, org) if c.kind == kind and str(c.target_id) == target]
    assert len(found) == 1, (kind, candidates(client, org))
    return found[0]


Publish = Callable[[Republish], Awaitable[None]]


def reconciler(
    client: Any, worker_app: Celery, redis_url: str, *, publish: Publish | None = None,
    backlog: Callable[[str], Awaitable[QueueDepth | None]] | None = None, **policy: Any,
) -> Callable[[dispatch_repo.Candidate], str]:  # fmt: skip
    """The production reconciler (real publish into RabbitMQ, real queue depth), per candidate."""

    def handle(c: dispatch_repo.Candidate) -> str:
        async def go() -> str:
            worker_redis_ = aredis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
            try:

                async def real_publish(plan: Republish) -> None:
                    await republish(worker_app, worker_redis_, plan)

                async def real_backlog(task: str) -> QueueDepth | None:
                    return await asyncio.to_thread(queue_depth, worker_app, task)

                rec = TaskReconciler(
                    client.app.state.agents.db, publish=publish or real_publish,
                    backlog=backlog or real_backlog, policy=RecoveryPolicy(**policy),
                )  # fmt: skip
                return await rec.handle(c)
            finally:
                await worker_redis_.aclose()

        result: str = client.portal.call(go)
        return result

    return handle


def recovery_row(pg: PostgresInfo, kind: str, target: str) -> dict[str, Any]:
    found = sql(pg, "SELECT * FROM task_recovery WHERE kind = $1 AND target_id = $2",
                kind, uuid.UUID(target))  # fmt: skip
    assert len(found) == 1
    return found[0]


def audit(pg: PostgresInfo, org: Org, action: str, resource: str) -> list[dict[str, Any]]:
    found = sql(pg, "SELECT details FROM audit_log WHERE tenant_id = $1 AND action = $2 "
                    "AND resource_id = $3", org.tenant_id, action, resource)  # fmt: skip
    return [{"details": json.loads(r["details"])} for r in found]


def lost_run(org: Org, pg: PostgresInfo, text: str = "When does the launch move?") -> str:
    """A run whose message never reached the broker (dispatch held), queued for 30 days."""
    agent = make_agent(org)
    run_id = str(start(org, agent["id"], text).json()["id"])
    age(pg, "UPDATE agent_runs SET created_at = created_at - interval '30 days' WHERE id = $1",
        uuid.UUID(run_id))  # fmt: skip
    return run_id


def stale(pg: PostgresInfo, run_id: str) -> None:
    """The run's worker stopped reporting long ago (and no redelivery came)."""
    age(pg, "UPDATE agent_runs SET heartbeat_at = clock_timestamp() - interval '30 days', "
            "created_at = created_at - interval '30 days', "
            "started_at = started_at - interval '30 days' WHERE id = $1",
        uuid.UUID(run_id))  # fmt: skip


async def _drop(plan: Republish) -> None:
    """A publish the broker accepted but whose message then vanished."""


@pytest.fixture
def pg(infra: Any) -> PostgresInfo:
    return infra.pg  # type: ignore[no-any-return]


# ================================================================== lost after creation


def test_a_lost_run_message_is_republished_and_the_run_completes_once(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    run_id = lost_run(org, pg)
    c = candidate(client, org, "agent_queued", run_id)
    assert c.fingerprint == "queued"

    assert reconciler(client, worker_app, redis_url)(c) == "republished"
    done = wait_run(org, run_id, timeout=90)

    assert done["status"] == "succeeded", done
    assert len(provider.calls) == 1
    assert kinds(org, run_id).count("started") == 1
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["attempts"], row["last_outcome"], row["terminal_at"]) == (1, "republished", None)
    assert audit(pg, org, "task.recovery_republished", run_id)[0]["details"] == {
        "kind": "agent_queued", "task": RUN_TASK, "attempt": 1,
    }  # fmt: skip
    # The next pass sees the progress and closes the record; nothing is a candidate any more.
    client.portal.call(_resolve, client)
    assert recovery_row(pg, "agent_queued", run_id)["resolved_at"] is not None
    assert candidates(client, org) == []


async def _resolve(client: Any) -> int:
    async with client.app.state.agents.db.scoped(platform_context()) as session:
        return await dispatch_repo.resolve(session)


def test_a_run_whose_publish_failed_while_the_broker_was_down_is_recovered(
    client: Any, org: Org, worker: Any, worker_app: Celery, redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    """Worker/broker unavailable during publication: the API answers 503, the run row stays."""
    ready(org, PLAN)
    worker.script(reply(ANSWER))

    async def broker_down(*_: Any) -> None:
        raise ConnectionError("broker unavailable")

    client.app.state.agents._dispatch = broker_down
    agent = make_agent(org)
    resp = start(org, agent["id"], "When does the launch move?")
    assert resp.status_code == 503, resp.text
    runs = org.get("/v1/agent-runs", "member").json()["items"]
    run_id = str(runs[0]["id"])
    assert runs[0]["status"] == "queued"
    age(pg, "UPDATE agent_runs SET created_at = created_at - interval '30 days' WHERE id = $1",
        uuid.UUID(run_id))  # fmt: skip

    c = candidate(client, org, "agent_queued", run_id)
    handle = reconciler(client, worker_app, redis_url)

    # The broker refuses the re-publication too: the attempt is given back, nothing is lost.
    async def refused(plan: Republish) -> None:
        raise ConnectionError("broker unavailable")

    assert reconciler(client, worker_app, redis_url, publish=refused, **FAST)(c) == (
        "publish_failed"
    )
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["attempts"], row["total_attempts"], row["last_outcome"]) == (0, 0, "publish_failed")
    age(pg, "UPDATE task_recovery SET next_attempt_at = clock_timestamp() WHERE target_id = $1",
        uuid.UUID(run_id))  # fmt: skip
    assert handle(candidate(client, org, "agent_queued", run_id)) == "republished"
    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"


def test_a_queue_without_a_consumer_or_with_a_backlog_defers_without_counting(
    client: Any, org: Org, held: list[uuid.UUID], worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    run_id = lost_run(org, pg)
    published: list[Republish] = []

    async def record(plan: Republish) -> None:
        published.append(plan)

    async def no_consumer(task: str) -> QueueDepth:
        return QueueDepth(messages=0, consumers=0)

    async def backlog(task: str) -> QueueDepth:
        return QueueDepth(messages=3, consumers=1)

    c = candidate(client, org, "agent_queued", run_id)
    assert reconciler(client, worker_app, redis_url, publish=record, backlog=no_consumer,
                      **FAST)(c) == "deferred_no_consumer"  # fmt: skip
    assert reconciler(client, worker_app, redis_url, publish=record, backlog=backlog,
                      **FAST)(c) == "deferred_backlog"  # fmt: skip
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["attempts"], row["total_attempts"], row["deferrals"]) == (0, 0, 2)
    assert published == []
    org.post(f"/v1/agent-runs/{run_id}/cancel", "member")


# ================================================================== duplicates and races


def test_a_late_original_and_the_recovery_run_the_run_once(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    """The 'lost' message was only late: both it and the re-publication arrive. One lock, one
    run, one model call."""
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    run_id = lost_run(org, pg)
    c = candidate(client, org, "agent_queued", run_id)
    assert reconciler(client, worker_app, redis_url)(c) == "republished"
    worker_app.send_task(RUN_TASK, kwargs={"tenant_id": str(org.tenant_id), "run_id": run_id,
                                           "idempotency_key": f"run:{run_id}"})  # fmt: skip
    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"
    asyncio.run(asyncio.sleep(3))  # let the duplicate be consumed
    assert len(provider.calls) == 1
    assert kinds(org, run_id).count("started") == 1
    assert kinds(org, run_id).count("finished") == 1


def test_two_reconcilers_racing_on_one_task_publish_it_once(
    client: Any, org: Org, held: list[uuid.UUID], worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    run_id = lost_run(org, pg)
    c = candidate(client, org, "agent_queued", run_id)
    published: list[Republish] = []

    async def slow_record(plan: Republish) -> None:
        await asyncio.sleep(0.2)
        published.append(plan)

    async def go() -> list[str]:
        async def none(task: str) -> None:
            return None

        a = TaskReconciler(client.app.state.agents.db, publish=slow_record, backlog=none,
                           policy=RecoveryPolicy())  # fmt: skip
        b = TaskReconciler(client.app.state.agents.db, publish=slow_record, backlog=none,
                           policy=RecoveryPolicy())  # fmt: skip
        return list(await asyncio.gather(a.handle(c), b.handle(c), a.handle(c)))

    outcomes = sorted(client.portal.call(go))
    assert outcomes == ["busy", "busy", "republished"]
    assert len(published) == 1
    assert recovery_row(pg, "agent_queued", run_id)["attempts"] == 1
    # In backoff: not a candidate until the backoff has passed.
    assert [x for x in candidates(client, org) if str(x.target_id) == run_id] == []
    org.post(f"/v1/agent-runs/{run_id}/cancel", "member")


def test_a_reconciler_that_dies_between_commit_and_publish_is_recovered_by_the_next_pass(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    ready(org, PLAN)
    worker.script(reply(ANSWER))
    run_id = lost_run(org, pg)

    c = candidate(client, org, "agent_queued", run_id)

    async def died_after_commit() -> None:
        # Exactly what a reconciler process killed between its commit and its publish leaves:
        # the decision committed, no message sent.
        async def none(task: str) -> None:
            return None

        rec = TaskReconciler(client.app.state.agents.db, publish=_drop, backlog=none,
                             policy=RecoveryPolicy())  # fmt: skip
        async with client.app.state.agents.db.scoped(recovery_context(org.tenant_id)) as s:
            decision = await rec._decide(s, c, {})
        assert decision.outcome == "republished"
        assert decision.plan is not None

    client.portal.call(died_after_commit)
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["attempts"], row["last_outcome"]) == (1, "republished")  # committed, counted
    assert [x for x in candidates(client, org) if str(x.target_id) == run_id] == []  # backoff
    # The backoff passes; a new reconciler process finds it again and publishes for real.
    age(pg, "UPDATE task_recovery SET next_attempt_at = clock_timestamp() WHERE target_id = $1",
        uuid.UUID(run_id))  # fmt: skip
    assert (
        reconciler(client, worker_app, redis_url)(candidate(client, org, "agent_queued", run_id))
        == "republished"
    )
    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"
    assert recovery_row(pg, "agent_queued", run_id)["attempts"] == 2


# ================================================================== stale running runs


def test_a_stale_run_whose_redelivery_never_came_resumes_from_its_checkpoint(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo, worker_redis: redis.Redis,
) -> None:  # fmt: skip
    """Claimed by a delivery that died; its message was then acknowledged (or dropped) so no
    redelivery comes. An earlier delivery's completion marker for the same key is still in
    Redis: the recovery must not be swallowed by it."""
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    run_id = str(start(org, make_agent(org)["id"], "When does the launch move?").json()["id"])
    claim_like_a_crashed_delivery(client, org, run_id)
    stale(pg, run_id)
    marker = done_key(org.tenant_id, RUN_TASK, f"run:{run_id}")
    worker_redis.set(marker, '{"status": "awaiting_approval"}', ex=3600)

    c = candidate(client, org, "agent_stale", run_id)
    assert c.fingerprint.startswith("running:0:")
    assert reconciler(client, worker_app, redis_url)(c) == "republished"
    done = wait_run(org, run_id, timeout=90)

    assert done["status"] == "succeeded", done
    assert len(provider.calls) == 1  # resumed from the checkpoint, not started over
    assert kinds(org, run_id).count("started") == 1


def test_a_lost_approval_resume_is_republished_and_the_call_runs_once(
    client: Any, org: Org, worker: Any, mcp: FakeMCPServer, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    worker.script(reply(DELETE), reply('{"final": "INSUFFICIENT_EVIDENCE"}'))
    run_id = str(start(org, delete_agent(org)["id"], "Remove the old VPN page").json()["id"])
    approval = pending_approval(org, run_id)

    async def lost(*args: Any) -> None:  # the resume message never reaches the broker
        return None

    client.app.state.approvals._resume = lost
    assert org.post(f"/v1/approvals/{approval}/approve", "approver", json={}).status_code == 200
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "running"
    stale(pg, run_id)

    assert (
        reconciler(client, worker_app, redis_url)(candidate(client, org, "agent_stale", run_id))
        == "republished"
    )
    done = wait_run(org, run_id, timeout=90)

    assert done["status"] == "succeeded", done
    assert delete_calls(mcp) == 1  # the approved call ran exactly once
    assert audit(pg, org, "task.recovery_republished", run_id)[0]["details"]["task"] == (
        RESUME_TASK
    )


def test_a_claimed_call_without_an_outcome_is_never_resent_by_a_recovered_resume(
    client: Any, org: Org, worker: Any, mcp: FakeMCPServer, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    """M2.2: the resume claimed the non-idempotent call (always before sending), then its
    message vanished. The recovered resume finds the claim: the outcome is unknown, the call is
    not sent again, and unknown stays distinct from refused and failed."""
    worker.script(reply(DELETE), reply('{"final": "INSUFFICIENT_EVIDENCE"}'))
    run_id = str(start(org, delete_agent(org)["id"], "Remove the old VPN page").json()["id"])
    approval = pending_approval(org, run_id)

    async def lost(*args: Any) -> None:
        return None

    client.app.state.approvals._resume = lost
    assert org.post(f"/v1/approvals/{approval}/approve", "approver", json={}).status_code == 200

    async def claimed() -> None:
        async with client.app.state.agents.db.scoped(task_context(org)) as session:
            await approval_repo.clear_arguments(session, uuid.UUID(approval), executed=True)

    client.portal.call(claimed)
    stale(pg, run_id)
    assert (
        reconciler(client, worker_app, redis_url)(candidate(client, org, "agent_stale", run_id))
        == "republished"
    )
    done = wait_run(org, run_id, timeout=90)

    assert done["status"] == "succeeded", done
    assert delete_calls(mcp) == 0
    events = events_of(org, run_id)
    assert [e for e in events if e["type"] in ("tool_refused", "tool_result")] == []
    assert [e["payload"]["reason"] for e in events if e["type"] == "tool_outcome_unknown"] == [
        "outcome_not_recorded"
    ]
    outcome = sql(pg, "SELECT outcome FROM approval_requests WHERE id = $1", uuid.UUID(approval))
    assert outcome == [{"outcome": "unknown"}]


# ================================================================== retry exhaustion


def test_a_queued_run_whose_republications_all_vanish_ends_cancelled_and_audited(
    client: Any, org: Org, held: list[uuid.UUID], worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    run_id = lost_run(org, pg)
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=2, **FAST)
    outcomes = [handle(candidate(client, org, "agent_queued", run_id)) for _ in range(3)]

    assert outcomes == ["republished", "republished", "exhausted"]
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert run["status"] == "cancelled"
    finished = [e["payload"] for e in events_of(org, run_id) if e["type"] == "finished"]
    assert finished == [{"status": "cancelled", "error_code": "recovery_exhausted", "steps": 0}]
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["attempts"], row["last_outcome"]) == (2, "exhausted")
    assert row["terminal_at"] is not None
    assert audit(pg, org, "task.recovery_exhausted", run_id) == [
        {"details": {"kind": "agent_queued"}}
    ]
    assert candidates(client, org) == []  # never picked up again


def test_an_exhausted_stale_run_records_its_unresolved_call_as_unknown_and_fails(
    client: Any, org: Org, worker: Any, mcp: FakeMCPServer, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    worker.script(reply(DELETE))
    run_id = str(start(org, delete_agent(org)["id"], "Remove the old VPN page").json()["id"])
    approval = pending_approval(org, run_id)

    async def lost(*args: Any) -> None:
        return None

    client.app.state.approvals._resume = lost
    assert org.post(f"/v1/approvals/{approval}/approve", "approver", json={}).status_code == 200

    async def claimed() -> None:
        async with client.app.state.agents.db.scoped(task_context(org)) as session:
            await approval_repo.clear_arguments(session, uuid.UUID(approval), executed=True)

    client.portal.call(claimed)
    stale(pg, run_id)
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)
    assert handle(candidate(client, org, "agent_stale", run_id)) == "republished"
    assert handle(candidate(client, org, "agent_stale", run_id)) == "exhausted"

    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert (run["status"], run["error_code"]) == ("failed", "recovery_exhausted")
    assert delete_calls(mcp) == 0  # the recovery never sends a call itself
    events = events_of(org, run_id)
    assert [e["payload"] for e in events if e["type"] == "tool_outcome_unknown"] == [
        {"tool": "wiki_delete_page", "reason": "recovery_exhausted", "approval_id": approval}
    ]
    assert [e["payload"]["error_code"] for e in events if e["type"] == "finished"] == [
        "recovery_exhausted"
    ]
    assert sql(pg, "SELECT outcome FROM approval_requests WHERE id = $1",
               uuid.UUID(approval)) == [{"outcome": "unknown"}]  # fmt: skip
    assert len(audit(pg, org, "agent.tool_outcome_unknown", approval)) == 1
    details = audit(pg, org, "task.recovery_exhausted", run_id)[0]["details"]
    assert details == {"kind": "agent_stale", "unknown_outcomes": [approval]}


# ================================================================== document ingestion


def test_a_lost_ingestion_message_is_republished_and_the_document_becomes_ready(
    client: Any, org: Org, no_auto_publish: None, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    document_id = upload(org)
    assert document(org, document_id)["ingestion"]["status"] == "pending"
    age(pg, "UPDATE document_ingestions SET updated_at = updated_at - interval '30 days', "
            "created_at = created_at - interval '30 days' WHERE document_id = $1",
        uuid.UUID(document_id))  # fmt: skip
    c = candidate(client, org, "doc_pending", document_id)
    assert c.fingerprint == "pending:0"

    assert reconciler(client, worker_app, redis_url)(c) == "republished"
    wait_for_status(org, document_id, "ready", timeout=90)


def test_a_stale_processing_ingestion_is_reset_and_resumed(
    client: Any, org: Org, no_auto_publish: None, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    document_id = upload(org)
    # A delivery started the attempt and died; no redelivery came.
    age(pg, "UPDATE document_ingestions SET status = 'processing', attempts = 1, "
            "started_at = clock_timestamp() - interval '30 days', "
            "updated_at = clock_timestamp() - interval '30 days', "
            "created_at = created_at - interval '31 days' WHERE document_id = $1",
        uuid.UUID(document_id))  # fmt: skip
    c = candidate(client, org, "doc_stale", document_id)
    assert c.fingerprint.startswith("processing:1:")

    assert reconciler(client, worker_app, redis_url)(c) == "republished"
    body = wait_for_status(org, document_id, "ready", timeout=90)
    assert body["ingestion"]["attempts"] == 2


def test_a_recovery_ingestion_superseded_by_a_newer_attempt_does_nothing(
    client: Any, org: Org, no_auto_publish: None, worker_app: Celery,
) -> None:  # fmt: skip
    document_id = upload(org)
    result = send(worker_app, INGEST_TASK, org.tenant_id, document_id)  # the late original
    assert result["status"] == "ready"
    # The recovery's message for attempt 0 arrives after: nothing changes.
    dup = send(worker_app, INGEST_TASK, org.tenant_id, document_id, expect_attempts=0)
    assert dup == {"status": "ready", "skipped": True}
    assert document(org, document_id)["ingestion"]["attempts"] == 1


def test_a_recovery_ingestion_never_restarts_a_newer_processing_attempt(
    client: Any, org: Org, no_auto_publish: None, worker_app: Celery, pg: PostgresInfo,
) -> None:  # fmt: skip
    document_id = upload(org)
    age(pg, "UPDATE document_ingestions SET status = 'processing', attempts = 3 "
            "WHERE document_id = $1", uuid.UUID(document_id))  # fmt: skip
    dup = send(worker_app, INGEST_TASK, org.tenant_id, document_id, expect_attempts=0)
    assert dup == {"status": "processing", "skipped": True, "reason": "superseded"}
    assert document(org, document_id)["ingestion"]["attempts"] == 3


def test_an_ingestion_whose_republications_all_vanish_fails_and_can_be_retried(
    client: Any, org: Org, no_auto_publish: None, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    document_id = upload(org)
    age(pg, "UPDATE document_ingestions SET updated_at = updated_at - interval '30 days', "
            "created_at = created_at - interval '30 days' WHERE document_id = $1",
        uuid.UUID(document_id))  # fmt: skip
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)
    assert handle(candidate(client, org, "doc_pending", document_id)) == "republished"
    assert handle(candidate(client, org, "doc_pending", document_id)) == "exhausted"

    ingestion = document(org, document_id)["ingestion"]
    assert (ingestion["status"], ingestion["error_code"]) == ("failed", "recovery_exhausted")
    assert audit(pg, org, "task.recovery_exhausted", document_id) == [
        {"details": {"kind": "doc_pending"}}
    ]
    # The user's retry still works (failed -> pending).
    retry = org.post(f"/v1/documents/{document_id}/ingestion", "member")
    assert retry.status_code == 202, retry.text
    assert document(org, document_id)["ingestion"]["status"] == "pending"


# ================================================================== the scan's boundaries


def test_the_scan_refuses_a_workspace_context_and_the_runtime_role_cannot_delete_records(
    client: Any,
    org: Org,
    held: list[uuid.UUID],
    pg: PostgresInfo,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    run_id = lost_run(org, pg)

    async def from_workspace() -> None:
        async with client.app.state.agents.db.scoped(task_context(org)) as session:
            await dispatch_repo.scan(session, limit=10, thresholds=RecoveryPolicy().thresholds())

    with pytest.raises(DBAPIError, match="platform context"):
        client.portal.call(from_workspace)

    async def delete_record() -> None:
        async with client.app.state.agents.db.scoped(task_context(org)) as session:
            await session.execute(text("DELETE FROM task_recovery"))

    with pytest.raises(DBAPIError, match="permission denied"):
        client.portal.call(delete_record)

    async def read_schedule() -> None:
        async with client.app.state.agents.db.scoped(platform_context()) as session:
            await session.execute(text("SELECT * FROM scheduled_jobs"))

    with pytest.raises(DBAPIError, match="permission denied"):
        client.portal.call(read_schedule)
    org.post(f"/v1/agent-runs/{run_id}/cancel", "member")


# ================================================================== broker restart


def _broker_port(container: Any, timeout: float = 60) -> int:
    """The published host port. Right after a container (re)start Docker may not have published
    the mapping yet (seen on Docker Desktop: "Port mapping ... is not available"), so wait for
    it instead of failing on the first look."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        try:
            return int(container.get_exposed_port(5672))
        except ConnectionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def _broker_app(container: Any, password: str) -> Celery:
    from nexus.tasks.app import create_celery_app
    from tests.conftest import build_settings

    url = (f"amqp://nexus:{password}@{container.get_container_host_ip()}:"
           f"{_broker_port(container)}//")  # fmt: skip
    return create_celery_app(build_settings(celery_broker_url=url))


def _wait_broker(app: Celery, timeout: float = 90) -> None:
    import time

    deadline = time.monotonic() + timeout
    while True:
        try:
            with app.connection_for_write() as conn:
                conn.ensure_connection(max_retries=1)
                for queue in app.conf.task_queues:  # the work queues, as a worker declares them
                    queue(conn.default_channel).declare()
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def test_recovery_survives_a_real_broker_restart_and_a_message_lost_with_it(
    client: Any, org: Org, held: list[uuid.UUID], redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    """A dedicated RabbitMQ (the shared one keeps serving the other tests): while it is down the
    re-publication fails and is given back; once it is up again the run is re-published and the
    message is durable across a restart; a message lost by the broker is re-published again."""
    import secrets

    from testcontainers.rabbitmq import RabbitMqContainer

    from tests.integration.conftest import RABBITMQ_IMAGE

    password = secrets.token_urlsafe(12)
    run_id = lost_run(org, pg)
    with RabbitMqContainer(RABBITMQ_IMAGE, username="nexus", password=password) as broker:
        app = _broker_app(broker, password)
        _wait_broker(app)
        docker_ct = broker.get_wrapped_container()

        async def worker_attached(task: str) -> QueueDepth:
            # The real ready-message count; no worker is attached to this dedicated broker, so
            # its consumer is simulated (the production check reads both from the broker).
            depth = await asyncio.to_thread(queue_depth, app, task)
            return QueueDepth(messages=depth.messages, consumers=1)

        def handle(c: dispatch_repo.Candidate) -> str:
            return reconciler(client, app, redis_url, backlog=worker_attached, **FAST)(c)

        def agents_queue() -> int:
            return queue_depth(app, RUN_TASK).messages

        docker_ct.stop(timeout=10)  # the broker is down
        assert handle(candidate(client, org, "agent_queued", run_id)) == "publish_failed"
        row = recovery_row(pg, "agent_queued", run_id)
        assert (row["attempts"], row["last_outcome"]) == (0, "publish_failed")

        docker_ct.start()  # back (possibly on another host port)
        docker_ct.reload()
        app = _broker_app(broker, password)
        _wait_broker(app)
        assert handle(candidate(client, org, "agent_queued", run_id)) == "republished"
        assert agents_queue() == 1

        docker_ct.restart(timeout=10)  # a confirmed, persistent recovery message survives
        docker_ct.reload()
        app = _broker_app(broker, password)
        _wait_broker(app)
        assert agents_queue() == 1

        # The broker loses the message anyway (an unpersisted or in-flight message on a crash).
        with app.connection_for_write() as conn:
            conn.default_channel.queue_purge("agents")
        assert agents_queue() == 0
        c = candidate(client, org, "agent_queued", run_id)
        # With the worker down as well (no consumer: the real broker reading), the attempt is
        # deferred: nothing counted, nothing published into the void.
        assert reconciler(client, app, redis_url, **FAST)(c) == "deferred_no_consumer"
        assert handle(c) == "republished"
        assert agents_queue() == 1
        row = recovery_row(pg, "agent_queued", run_id)
        assert (row["attempts"], row["total_attempts"]) == (2, 2)
    org.post(f"/v1/agent-runs/{run_id}/cancel", "member")


def test_a_full_pass_resolves_scans_decides_and_reports(
    client: Any, org: Org, held: list[uuid.UUID], pg: PostgresInfo,
) -> None:  # fmt: skip
    """``run()``: resolve, scan (every workspace), decide each candidate independently. The
    publish is recorded here, so work other tests left in the shared database goes nowhere."""
    run_id = lost_run(org, pg)
    published: list[Republish] = []

    async def record(plan: Republish) -> None:
        published.append(plan)

    async def go() -> Any:
        async def none(task: str) -> None:
            return None

        rec = TaskReconciler(client.app.state.agents.db, publish=record, backlog=none,
                             policy=RecoveryPolicy(batch=1000))  # fmt: skip
        return await rec.run()

    report = client.portal.call(go)
    ours = [p for p in published if p.tenant_id == org.tenant_id]
    assert ours == [Republish(RUN_TASK, org.tenant_id, f"run:{run_id}", {"run_id": run_id})]
    assert report.candidates >= 1
    assert report.outcomes["agent_queued:republished"] >= 1
    assert "error" not in {k.split(":")[1] for k in report.outcomes}
    org.post(f"/v1/agent-runs/{run_id}/cancel", "member")
