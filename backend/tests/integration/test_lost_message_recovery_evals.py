# ruff: noqa: F811 - pytest fixtures imported from the shared evaluation and RAG test modules
"""Milestone 5: evaluation runs whose broker message was lost are recovered (real stack).

An evaluation is a chain of batch tasks; each publishes the next. A lost first message leaves the
run ``queued``; a lost successor leaves it ``running`` with a prefix of its cases scored, and
blocks every new evaluation of the workspace (one active run). The reconciler publishes
``evals.recover``; the agent-worker finds the batch holding the first unscored case and publishes
exactly that batch under its original idempotency key. Batch size 3 (the batch tests' worker).
"""

from __future__ import annotations

import uuid
from typing import Any

from celery import Celery

from nexus.tasks.evaluations import EVAL_RECOVER_TASK
from tests.integration.conftest import PostgresInfo
from tests.integration.mgmt_support import Org
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_evaluation_batches import (  # noqa: F401 - shared fixtures
    BATCH,
    assert_each_case_once,
    make_dataset,
    org,
    scored_first,
    start,
    worker,
)
from tests.integration.test_evaluations import held, wait_run  # noqa: F401
from tests.integration.test_lost_message_recovery import (
    FAST,
    _drop,
    age,
    audit,
    candidate,
    reconciler,
    recovery_row,
)
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    MODELS_TOML,
    PLAN,
    _release_result_subscriptions,
    client,
    infra,
    models_file,
    ready,
    upstream,
)


def stale_eval(pg: PostgresInfo, run_id: str) -> None:
    """No case of the run has been scored for 30 days (and it has been running that long)."""
    rid = uuid.UUID(run_id)
    age(pg, "UPDATE eval_runs SET created_at = created_at - interval '31 days', "
            "started_at = coalesce(started_at, clock_timestamp()) - interval '30 days' "
            "WHERE id = $1", rid)  # fmt: skip
    age(pg, "UPDATE eval_results SET created_at = created_at - interval '30 days' "
            "WHERE run_id = $1", rid)  # fmt: skip


def test_a_lost_first_evaluation_message_is_republished(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, infra: Any,
) -> None:  # fmt: skip
    ready(org, PLAN)
    data = make_dataset(org, 5)
    run_id = start(org, data)
    age(infra.pg, "UPDATE eval_runs SET created_at = created_at - interval '30 days' "
                  "WHERE id = $1", uuid.UUID(run_id))  # fmt: skip

    assert (
        reconciler(client, worker_app, redis_url)(candidate(client, org, "eval_queued", run_id))
        == "republished"
    )
    run = wait_run(org, run_id)
    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 5)


def test_a_lost_successor_batch_is_republished_and_no_case_is_scored_twice(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, infra: Any,
) -> None:  # fmt: skip
    """Batch 1 (cases 1-3) finished; its successor's message vanished."""
    ready(org, PLAN)
    data = make_dataset(org, 8)
    run_id = scored_first(client, org, data, upto=BATCH)
    stale_eval(infra.pg, run_id)
    c = candidate(client, org, "eval_stale", run_id)
    assert c.fingerprint == f"running:{BATCH}"

    assert reconciler(client, worker_app, redis_url)(c) == "republished"
    run = wait_run(org, run_id)

    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 8)
    assert [r["latency_ms"] for r in run["results"][:BATCH]] == [4242] * BATCH  # kept
    assert audit(infra.pg, org, "task.recovery_republished", run_id)[0]["details"]["task"] == (
        EVAL_RECOVER_TASK
    )


def test_a_batch_lost_midway_resumes_at_its_own_boundary(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, infra: Any,
) -> None:  # fmt: skip
    """Cases 1-4 scored: batch 2 (cases 4-6) was cut short. It is republished as batch 2 (the
    same key as the lost message), which skips case 4."""
    ready(org, PLAN)
    data = make_dataset(org, 7)
    run_id = scored_first(client, org, data, upto=BATCH + 1)
    stale_eval(infra.pg, run_id)

    assert (
        reconciler(client, worker_app, redis_url)(candidate(client, org, "eval_stale", run_id))
        == "republished"
    )
    run = wait_run(org, run_id)

    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 7)
    assert [r["latency_ms"] for r in run["results"][: BATCH + 1]] == [4242] * (BATCH + 1)


def test_a_running_evaluation_with_nothing_scored_restarts_its_first_batch(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, infra: Any,
) -> None:  # fmt: skip
    ready(org, PLAN)
    data = make_dataset(org, 4)
    run_id = scored_first(client, org, data, upto=0)
    stale_eval(infra.pg, run_id)

    assert (
        reconciler(client, worker_app, redis_url)(candidate(client, org, "eval_stale", run_id))
        == "republished"
    )
    run = wait_run(org, run_id)
    assert run["status"] == "succeeded", run
    assert_each_case_once(run, 4)


def test_an_evaluation_whose_republications_all_vanish_fails_and_frees_the_workspace(
    client: Any, org: Org, worker: Any, held: list[uuid.UUID], worker_app: Celery,
    redis_url: str, infra: Any,
) -> None:  # fmt: skip
    data = make_dataset(org, 6)
    run_id = scored_first(client, org, data, upto=BATCH)
    stale_eval(infra.pg, run_id)
    handle = reconciler(client, worker_app, redis_url, publish=_drop, max_attempts=1, **FAST)

    assert handle(candidate(client, org, "eval_stale", run_id)) == "republished"
    assert handle(candidate(client, org, "eval_stale", run_id)) == "exhausted"

    run = org.get(f"/v1/evals/runs/{run_id}", "member").json()
    assert (run["status"], run["error_code"]) == ("failed", "recovery_exhausted")
    assert recovery_row(infra.pg, "eval_stale", run_id)["terminal_at"] is not None
    assert audit(infra.pg, org, "task.recovery_exhausted", run_id) == [
        {"details": {"kind": "eval_stale"}}
    ]
    # The workspace may start an evaluation again (the active run ended).
    again = org.post(f"/v1/evals/datasets/{data['id']}/runs", "developer", json={})
    assert again.status_code == 202, again.text
