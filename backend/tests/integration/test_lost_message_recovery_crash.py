# ruff: noqa: F811 - pytest fixtures imported from the shared agent, RAG and recovery test modules
"""Milestone 5 follow-up: crash injection at every boundary of a recovery re-publication, and the
races around retry exhaustion.

A re-publication has four steps, in this order:

1. the decision commits (the attempt is counted, the backoff set);
2. the key's ``done`` marker is cleared (Redis);
3. the message is published (RabbitMQ);
4. the audit record ``task.recovery_republished`` is written.

A process killed between two steps is reproduced by performing exactly the steps before the
crash with the production functions, and nothing after. The next pass is then the production
reconciler. Same infrastructure as ``test_lost_message_recovery``.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import redis
import redis.asyncio as aredis
from celery import Celery

from nexus.modules.dispatch import repository as dispatch_repo
from nexus.modules.dispatch.recovery import (
    RecoveryPolicy,
    Republish,
    TaskReconciler,
    recovery_context,
)
from nexus.tasks.agents import RESUME_TASK, RUN_TASK
from nexus.tasks.dispatch import done_key, republish
from tests.fakes.mcp_server import FakeMCPServer
from tests.integration.conftest import PostgresInfo
from tests.integration.mgmt_support import Org
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    events_of,
    held,
    make_agent,
    reply,
    start,
    wait_run,
    worker,
)
from tests.integration.test_documents_ingestion import (  # noqa: F401
    WORKER_REDIS_DB,
    document,
    no_auto_publish,
    upload,
    wait_for_status,
    worker_app,
)
from tests.integration.test_lost_message_recovery import (  # noqa: F401
    FAST,
    _drop,
    _resolve,
    age,
    audit,
    candidate,
    candidates,
    lost_run,
    pg,
    reconciler,
    recovery_row,
    sql,
    stale,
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


async def _none(task: str) -> None:
    return None


def decide_only(client: Any, org: Org, c: dispatch_repo.Candidate, **policy: Any) -> Republish:
    """Step 1 only: the decision commits, then the process dies."""

    async def go() -> Republish:
        rec = TaskReconciler(client.app.state.agents.db, publish=_drop, backlog=_none,
                             policy=RecoveryPolicy(**policy))  # fmt: skip
        async with client.app.state.agents.db.scoped(recovery_context(org.tenant_id)) as session:
            decision = await rec._decide(session, c, {})
        assert decision.outcome == "republished"
        assert decision.plan is not None
        return decision.plan

    plan: Republish = client.portal.call(go)
    return plan


def publish_only(client: Any, worker_app: Celery, redis_url: str, plan: Republish) -> None:
    """Steps 2 and 3 (the production ``republish``), then the process dies before step 4."""

    async def go() -> None:
        worker_redis_ = aredis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
        try:
            await republish(worker_app, worker_redis_, plan)
        finally:
            await worker_redis_.aclose()

    client.portal.call(go)


def backoff_passed(pg: PostgresInfo, target: str) -> None:
    age(pg, "UPDATE task_recovery SET next_attempt_at = clock_timestamp() WHERE target_id = $1",
        uuid.UUID(target))  # fmt: skip


# ================================================================== crash boundaries


def test_a_crash_after_clearing_the_done_marker_and_before_publishing_is_recovered(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo, worker_redis: redis.Redis,
) -> None:  # fmt: skip
    """Steps 1 and 2 happened, 3 did not: the attempt is counted, the marker is gone, and no
    message exists. Nothing ran, nothing is lost; the next pass publishes."""
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    run_id = str(start(org, make_agent(org)["id"], "When does the launch move?").json()["id"])
    claim_like_a_crashed_delivery(client, org, run_id)
    stale(pg, run_id)
    marker = done_key(org.tenant_id, RUN_TASK, f"run:{run_id}")
    worker_redis.set(marker, '{"status": "awaiting_approval"}', ex=3600)

    plan = decide_only(client, org, candidate(client, org, "agent_stale", run_id))
    assert (plan.task, plan.idempotency_key) == (RUN_TASK, f"run:{run_id}")
    assert worker_redis.delete(marker) == 1  # republish() cleared it, then the process died

    asyncio.run(asyncio.sleep(2))
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "running"
    assert len(provider.calls) == 0  # a cleared marker alone starts nothing
    row = recovery_row(pg, "agent_stale", run_id)
    assert (row["attempts"], row["last_outcome"]) == (1, "republished")
    assert [c for c in candidates(client, org) if str(c.target_id) == run_id] == []  # backoff

    backoff_passed(pg, run_id)
    again = candidate(client, org, "agent_stale", run_id)
    assert reconciler(client, worker_app, redis_url)(again) == "republished"
    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"
    assert len(provider.calls) == 1
    assert kinds(org, run_id).count("started") == 1
    assert kinds(org, run_id).count("finished") == 1
    assert recovery_row(pg, "agent_stale", run_id)["attempts"] == 2


def test_a_crash_after_publishing_and_before_recording_is_recovered_without_a_second_run(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    """Steps 1-3 happened, 4 did not. The message is in the broker and runs once. The attempt was
    counted before the publish (write-ahead), so the next pass knows about it: it finds the
    progress, closes the record and publishes nothing. Only the audit record of that one
    re-publication is missing (the recovery row and the log line remain)."""
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    run_id = lost_run(org, pg)
    seen = candidate(client, org, "agent_queued", run_id)

    plan = decide_only(client, org, seen)
    publish_only(client, worker_app, redis_url, plan)

    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"
    assert audit(pg, org, "task.recovery_republished", run_id) == []
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["attempts"], row["total_attempts"], row["last_outcome"]) == (1, 1, "republished")

    # The restarted reconciler: the backoff has passed, and it still holds nothing to do.
    backoff_passed(pg, run_id)
    assert [c for c in candidates(client, org) if str(c.target_id) == run_id] == []
    assert reconciler(client, worker_app, redis_url)(seen) == "changed"  # a stale scan result
    client.portal.call(_resolve, client)
    assert recovery_row(pg, "agent_queued", run_id)["resolved_at"] is not None
    asyncio.run(asyncio.sleep(2))
    assert len(provider.calls) == 1
    assert kinds(org, run_id).count("started") == 1
    assert kinds(org, run_id).count("finished") == 1
    assert audit(pg, org, "task.recovery_republished", run_id) == []


def test_a_publish_that_reports_failure_but_was_delivered_runs_the_task_once(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    """The broker took the message but the confirmation was lost: the reconciler believes the
    publish failed and gives the attempt back. The message runs; the later pass finds a finished
    run and publishes nothing."""
    ready(org, PLAN)
    provider = worker.script(reply(ANSWER))
    run_id = lost_run(org, pg)

    async def delivered_then_error(plan: Republish) -> None:
        worker_redis_ = aredis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
        try:
            await republish(worker_app, worker_redis_, plan)
        finally:
            await worker_redis_.aclose()
        raise ConnectionError("confirmation lost")

    handle = reconciler(client, worker_app, redis_url, publish=delivered_then_error, **FAST)
    assert handle(candidate(client, org, "agent_queued", run_id)) == "publish_failed"
    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"
    backoff_passed(pg, run_id)
    assert [c for c in candidates(client, org) if str(c.target_id) == run_id] == []
    asyncio.run(asyncio.sleep(2))
    assert len(provider.calls) == 1
    assert kinds(org, run_id).count("finished") == 1


# ================================================================== late originals


def test_a_late_original_resume_and_the_recovered_resume_send_the_approved_call_once(
    client: Any, org: Org, worker: Any, mcp: FakeMCPServer, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    """The approval's resume message was only late. It and the recovery's re-publication carry
    the same idempotency key (``resume:<approval>``): one lock, one execution, and the approved
    non-idempotent call is sent exactly once (M2.2 claim-before-send is the hard guarantee)."""
    worker.script(reply(DELETE), reply('{"final": "INSUFFICIENT_EVIDENCE"}'))
    run_id = str(start(org, delete_agent(org)["id"], "Remove the old VPN page").json()["id"])
    approval = pending_approval(org, run_id)
    original: list[tuple[Any, ...]] = []

    async def late(*args: Any) -> None:  # held back, not lost
        original.append(args)

    client.app.state.approvals._resume = late
    assert org.post(f"/v1/approvals/{approval}/approve", "approver", json={}).status_code == 200
    assert len(original) == 1
    stale(pg, run_id)

    seen: list[Republish] = []

    async def record_and_publish(plan: Republish) -> None:
        seen.append(plan)
        worker_redis_ = aredis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
        try:
            await republish(worker_app, worker_redis_, plan)
        finally:
            await worker_redis_.aclose()

    handle = reconciler(client, worker_app, redis_url, publish=record_and_publish)
    assert handle(candidate(client, org, "agent_stale", run_id)) == "republished"
    # The recovery preserved the original task, key and payload exactly.
    assert [(p.task, p.idempotency_key, p.payload) for p in seen] == [
        (RESUME_TASK, f"resume:{approval}", {"run_id": run_id})
    ]
    # The late original arrives now, twice (a redelivery as well).
    for _ in range(2):
        worker_app.send_task(RESUME_TASK, kwargs={
            "tenant_id": str(org.tenant_id), "run_id": run_id,
            "idempotency_key": f"resume:{approval}",
        })  # fmt: skip
    done = wait_run(org, run_id, timeout=90)
    asyncio.run(asyncio.sleep(3))  # let every duplicate be consumed

    assert done["status"] == "succeeded", done
    assert delete_calls(mcp) == 1
    assert kinds(org, run_id).count("finished") == 1
    assert [e["type"] for e in events_of(org, run_id)].count("tool_result") == 1
    assert sql(pg, "SELECT outcome FROM approval_requests WHERE id = $1",
               uuid.UUID(approval)) == [{"outcome": "succeeded"}]  # fmt: skip


# ================================================================== exhaustion races


def test_exhaustion_never_ends_a_task_that_finished_meanwhile(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, pg: PostgresInfo,
) -> None:  # fmt: skip
    """The pass that would exhaust the run has already scanned it when the 'vanished' message
    finally runs. The decision re-reads the state under the run's row lock: the run is left
    exactly as its worker finished it."""
    ready(org, PLAN)
    worker.script(reply(ANSWER))
    run_id = lost_run(org, pg)
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)
    assert handle(candidate(client, org, "agent_queued", run_id)) == "republished"
    exhausting = candidate(client, org, "agent_queued", run_id)  # scanned: one attempt used up

    worker_app.send_task(RUN_TASK, kwargs={"tenant_id": str(org.tenant_id), "run_id": run_id,
                                           "idempotency_key": f"run:{run_id}"})  # fmt: skip
    assert wait_run(org, run_id, timeout=90)["status"] == "succeeded"

    assert handle(exhausting) == "changed"
    run = org.get(f"/v1/agent-runs/{run_id}", "member").json()
    assert (run["status"], run["error_code"]) == ("succeeded", None)
    assert kinds(org, run_id).count("finished") == 1
    assert audit(pg, org, "task.recovery_exhausted", run_id) == []
    row = recovery_row(pg, "agent_queued", run_id)
    assert (row["terminal_at"], row["last_outcome"]) == (None, "republished")


def test_reconcilers_racing_at_exhaustion_end_the_task_once(
    client: Any, org: Org, held: list[uuid.UUID], worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    run_id = lost_run(org, pg)
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)
    assert handle(candidate(client, org, "agent_queued", run_id)) == "republished"
    c = candidate(client, org, "agent_queued", run_id)
    published: list[Republish] = []

    async def record(plan: Republish) -> None:
        published.append(plan)

    async def go() -> list[str]:
        db = client.app.state.agents.db
        policy = RecoveryPolicy(max_attempts=1, backoff=0, backoff_max=0)
        recs = [TaskReconciler(db, publish=record, backlog=_none, policy=policy)
                for _ in range(4)]  # fmt: skip
        return list(await asyncio.gather(*(r.handle(c) for r in recs)))

    outcomes = sorted(client.portal.call(go))
    assert outcomes == ["changed", "changed", "changed", "exhausted"]
    assert published == []
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "cancelled"
    assert kinds(org, run_id).count("finished") == 1
    assert len(audit(pg, org, "task.recovery_exhausted", run_id)) == 1
    # Replayed long after: still nothing.
    assert handle(c) == "changed"
    assert kinds(org, run_id).count("finished") == 1
    assert len(audit(pg, org, "task.recovery_exhausted", run_id)) == 1


def test_a_failed_publish_after_the_terminal_outcome_gives_nothing_back(
    client: Any, org: Org, held: list[uuid.UUID], worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    """A reconciler that was slow to learn its publish failed must not reopen a record another
    reconciler has since made terminal."""
    run_id = lost_run(org, pg)
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)
    c = candidate(client, org, "agent_queued", run_id)
    assert handle(c) == "republished"
    assert handle(candidate(client, org, "agent_queued", run_id)) == "exhausted"
    before = recovery_row(pg, "agent_queued", run_id)

    async def late_failure() -> None:
        async with client.app.state.agents.db.scoped(recovery_context(org.tenant_id)) as session:
            await dispatch_repo.publish_failed(session, c.kind, c.target_id, c.fingerprint,
                                               delay=0)  # fmt: skip

    client.portal.call(late_failure)
    after = recovery_row(pg, "agent_queued", run_id)
    assert after == before
    assert after["terminal_at"] is not None
    assert org.get(f"/v1/agent-runs/{run_id}", "member").json()["status"] == "cancelled"


# ================================================================== after a terminal outcome


def test_a_retried_ingestion_whose_message_is_lost_again_is_recovered_after_exhaustion(
    client: Any, org: Org, no_auto_publish: None, worker_app: Celery, redis_url: str,
    pg: PostgresInfo,
) -> None:  # fmt: skip
    """Found in the Milestone 5 review. Exhaustion ends an ingestion ``failed``; the user's retry
    puts it back to ``pending`` with the same attempt number, so the same fingerprint. The
    terminal record must block only the stranding it ended: if the retry's message is lost too,
    the document is a candidate again (and the count starts over)."""
    document_id = upload(org)
    target = uuid.UUID(document_id)
    age(pg, "UPDATE document_ingestions SET updated_at = updated_at - interval '30 days', "
            "created_at = created_at - interval '30 days' WHERE document_id = $1",
        target)  # fmt: skip
    drop = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)
    assert drop(candidate(client, org, "doc_pending", document_id)) == "republished"
    assert drop(candidate(client, org, "doc_pending", document_id)) == "exhausted"
    assert document(org, document_id)["ingestion"]["status"] == "failed"

    retry = org.post(f"/v1/documents/{document_id}/ingestion", "member")
    assert retry.status_code == 202, retry.text
    assert document(org, document_id)["ingestion"]["status"] == "pending"
    assert candidates(client, org) == []  # just retried: not stranded

    # The terminal record still blocks a state that predates it (nothing can loop on it) ...
    age(pg, "UPDATE document_ingestions SET updated_at = clock_timestamp() - interval '30 days' "
            "WHERE document_id = $1", target)  # fmt: skip
    assert candidates(client, org) == []
    # ... but not a stranding that began after it: the retry's message was lost a day ago.
    age(pg, "UPDATE task_recovery SET terminal_at = clock_timestamp() - interval '60 days' "
            "WHERE target_id = $1", target)  # fmt: skip
    again = candidate(client, org, "doc_pending", document_id)
    assert again.fingerprint == "pending:0"

    assert reconciler(client, worker_app, redis_url)(again) == "republished"
    wait_for_status(org, document_id, "ready", timeout=90)
    row = recovery_row(pg, "doc_pending", document_id)
    assert (row["attempts"], row["total_attempts"], row["terminal_at"]) == (1, 1, None)
