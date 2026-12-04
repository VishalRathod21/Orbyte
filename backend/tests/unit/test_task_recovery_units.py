"""Milestone 5: the reconciler's policy, wire contracts and the scheduler's configuration."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

import nexus.tasks.agents as agent_tasks
import nexus.tasks.documents as document_tasks
import nexus.tasks.evaluations as eval_tasks
from nexus.core.config import Settings
from nexus.core.tenancy import PURPOSE_ACTORS, ActorType, SystemPurpose, TenantContext
from nexus.modules.dispatch import recovery
from nexus.modules.dispatch.recovery import RecoveryPolicy, Republish
from nexus.modules.dispatch.schedule import error_name
from nexus.tasks import dispatch as dispatch_tasks
from nexus.tasks.app import create_celery_app
from nexus.tasks.tenancy import (
    TASK_PURPOSES,
    TenantTaskRejected,
    enqueue_tenant_task,
    parse_tenant_id,
    tenant_task,
)
from tests.conftest import build_settings


def settings(**overrides: Any) -> Settings:
    return build_settings(**overrides)


# ------------------------------------------------------------------ backoff and attempt budget


def test_the_backoff_doubles_from_the_base_and_is_capped() -> None:
    policy = RecoveryPolicy(backoff=60, backoff_max=1800)
    assert [policy.delay(n) for n in range(1, 8)] == [60, 120, 240, 480, 960, 1800, 1800]
    assert policy.delay(0) == 60


def test_the_policy_reads_every_setting() -> None:
    s = settings(
        task_recovery_batch=7, task_recovery_agent_queued_seconds=31,
        task_recovery_agent_stale_seconds=61, task_recovery_eval_queued_seconds=32,
        task_recovery_eval_stale_seconds=301, task_recovery_doc_pending_seconds=62,
        task_recovery_doc_stale_seconds=302, task_recovery_max_attempts=3,
        task_recovery_backoff_seconds=11, task_recovery_backoff_max_seconds=99,
        task_recovery_max_total_attempts=9,
    )  # fmt: skip
    policy = RecoveryPolicy.from_settings(s)
    assert policy == RecoveryPolicy(7, 31, 61, 32, 301, 62, 302, 3, 11, 99, 9)
    assert policy.thresholds() == {
        "agent_queued": 31, "agent_stale": 61, "eval_queued": 32, "eval_stale": 301,
        "doc_pending": 62, "doc_stale": 302,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("name", "value"),
    [("task_recovery_agent_stale_seconds", 59), ("task_recovery_eval_stale_seconds", 299),
     ("task_recovery_doc_stale_seconds", 299), ("task_recovery_batch", 0),
     ("task_recovery_max_attempts", 0), ("scheduler_dispatch_lease_seconds", 9)],
)  # fmt: skip
def test_settings_refuse_thresholds_that_would_race_live_work(name: str, value: int) -> None:
    with pytest.raises(ValueError, match=name):
        settings(**{name: value})


def test_the_stale_agent_threshold_defaults_well_above_the_task_lease() -> None:
    s = settings()
    # A crashed worker's redelivery (after one lease) always gets the first chance.
    assert s.task_recovery_agent_stale_seconds >= 4 * s.task_lock_lease_seconds
    # The manual retry's stale window for ingestion (documents.service.STALE_PROCESSING).
    assert s.task_recovery_doc_stale_seconds == 900


# ------------------------------------------------------------------ wire contracts


def test_recovery_task_names_are_the_task_modules_names() -> None:
    assert recovery.AGENT_RUN_TASK == agent_tasks.RUN_TASK
    assert recovery.AGENT_RESUME_TASK == agent_tasks.RESUME_TASK
    assert recovery.EVAL_RUN_TASK == eval_tasks.EVAL_TASK
    assert recovery.EVAL_RECOVER_TASK == eval_tasks.EVAL_RECOVER_TASK
    assert recovery.INGEST_TASK == document_tasks.INGEST_TASK
    assert {
        recovery.AGENT_RUN_TASK, recovery.AGENT_RESUME_TASK, recovery.EVAL_RUN_TASK,
        recovery.EVAL_RECOVER_TASK, recovery.INGEST_TASK, eval_tasks.EVAL_BATCH_TASK,
    } == dispatch_tasks.RECOVERABLE_TASKS  # fmt: skip


def test_the_done_marker_key_is_the_frameworks() -> None:
    tenant = uuid.uuid4()
    # tasks.tenancy._run_once: base = nexus:tt:<tenant>:<task>:<key>, marker = base + ":done"
    assert dispatch_tasks.done_key(tenant, "nexus.tenant.agents.run", "run:x") == (
        f"nexus:tt:{tenant}:nexus.tenant.agents.run:run:x:done"
    )


@pytest.mark.parametrize(
    ("task", "queue"),
    [("nexus.tenant.agents.run", "agents"), ("nexus.tenant.agents.resume", "agents_priority"),
     ("nexus.tenant.evals.run", "agents"), ("nexus.tenant.evals.batch", "agents"),
     ("nexus.tenant.evals.recover", "agents"), ("nexus.tenant.documents.ingest", "ingest"),
     ("nexus.system.recover_tasks", "default"), ("nexus.system.scheduler_tick", "default"),
     ("nexus.retention.sweep", "retention")],
)  # fmt: skip
def test_recovered_and_scheduled_tasks_keep_their_routing(task: str, queue: str) -> None:
    app = create_celery_app(settings())
    assert dispatch_tasks.queue_of(app, task) == queue


async def test_republishing_refuses_any_task_not_on_the_recovery_list() -> None:
    plan = Republish("nexus.tenant.documents.deindex", uuid.uuid4(), None, {"document_id": "x"})
    with pytest.raises(ValueError, match="not recoverable"):
        await dispatch_tasks.republish(None, None, plan)


async def test_republishing_clears_only_its_own_keys_done_marker() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []
    deleted: list[str] = []

    class App:
        def send_task(self, name: str, **kw: Any) -> None:
            sent.append((name, kw["kwargs"]))

    class Redis:
        async def delete(self, key: str) -> None:
            deleted.append(key)

    tenant = uuid.uuid4()
    await dispatch_tasks.republish(
        App(), Redis(), Republish("nexus.tenant.agents.run", tenant, "run:r1", {"run_id": "r1"})
    )
    await dispatch_tasks.republish(
        App(), Redis(),
        Republish("nexus.tenant.documents.ingest", tenant, None,
                  {"document_id": "d1", "expect_attempts": 2}),
    )  # fmt: skip
    assert deleted == [f"nexus:tt:{tenant}:nexus.tenant.agents.run:run:r1:done"]
    assert sent == [
        ("nexus.tenant.agents.run",
         {"tenant_id": str(tenant), "run_id": "r1", "idempotency_key": "run:r1"}),
        ("nexus.tenant.documents.ingest",
         {"tenant_id": str(tenant), "document_id": "d1", "expect_attempts": 2}),
    ]  # fmt: skip


# ------------------------------------------------------------------ purposes


def test_the_dispatch_purposes_are_reviewed_and_never_a_tenant_tasks() -> None:
    assert PURPOSE_ACTORS[SystemPurpose.SYSTEM_DISPATCH] is ActorType.SYSTEM
    assert PURPOSE_ACTORS[SystemPurpose.TASK_RECOVERY] is ActorType.TASK
    assert SystemPurpose.TASK_RECOVERY not in TASK_PURPOSES
    assert SystemPurpose.SYSTEM_DISPATCH not in TASK_PURPOSES
    ctx = recovery.platform_context()
    assert ctx.tenant_id.int == 0
    assert ctx.user_id is None
    assert recovery.recovery_context(uuid.uuid4()).purpose is SystemPurpose.TASK_RECOVERY


# ------------------------------------------------------------------ scheduling


def test_beat_publishes_only_the_tick_with_the_durable_schedule() -> None:
    app = create_celery_app(settings(scheduler_tick_seconds=15))
    assert app.conf.beat_schedule == {
        "scheduler-tick": {"task": "nexus.system.scheduler_tick", "schedule": 15.0,
                           "options": {"expires": 15.0}},
    }  # fmt: skip


def test_the_legacy_beat_schedule_remains_available() -> None:
    app = create_celery_app(settings(scheduler_tick_seconds=0))
    assert set(app.conf.beat_schedule) == {"retention-sweep", "retention-ledger-flush"}


def test_job_definitions_follow_the_settings() -> None:
    jobs = dispatch_tasks.job_specs(settings())
    assert [(j.name, j.task, j.interval_seconds, j.max_runtime_seconds) for j in jobs] == [
        ("retention-sweep", "nexus.retention.sweep", 3600, 3000),
        ("retention-ledger-flush", "nexus.retention.flush_ledger", 60, 600),
        ("task-recovery", "nexus.system.recover_tasks", 60, 600),
    ]
    none = dispatch_tasks.job_specs(settings(
        retention_sweep_interval_seconds=0, retention_ledger_flush_interval_seconds=0,
        task_recovery_interval_seconds=0,
    ))  # fmt: skip
    assert none == []  # an interval of 0 disables the job (the claim disables it in the table)


def test_a_failed_run_records_only_the_exception_class() -> None:
    assert error_name(ConnectionError("password=hunter2 at db:5432")) == "ConnectionError"

    class OddError(Exception):
        pass

    OddError.__name__ = "not valid!"
    assert error_name(OddError()) == "Error"


# ------------------------------------------------------------------ security review (follow-up)

_SRC = Path(recovery.__file__).resolve().parents[2]


def _sources() -> dict[str, str]:
    return {
        p.relative_to(_SRC).as_posix(): p.read_text(encoding="utf-8") for p in _SRC.rglob("*.py")
    }


def test_only_the_dispatch_code_names_the_dispatch_purposes() -> None:
    """No request handler, service or other task can open the platform dispatch context or the
    reconciler's workspace context: the two purposes are named in three files only."""
    users = {
        path
        for path, text in _sources().items()
        if "SYSTEM_DISPATCH" in text or "TASK_RECOVERY" in text
    }
    assert users == {
        "core/tenancy.py",  # the definitions
        "modules/dispatch/recovery.py",  # the only place a context is built from them
        "modules/dispatch/repository.py",  # a docstring
        "tasks/tenancy.py",  # the exclusion from tenant-task purposes
    }


def test_only_workers_and_the_operator_cli_import_the_dispatch_code() -> None:
    importers = {
        path
        for path, text in _sources().items()
        if ("nexus.modules.dispatch" in text or "nexus.tasks.dispatch" in text
            or "from nexus.tasks import dispatch" in text)
        and not path.startswith("modules/dispatch/")
    }  # fmt: skip
    assert importers == {
        "cli.py", "tasks/app.py", "tasks/dispatch.py", "tasks/evaluations.py",
        "tasks/retention.py",
    }  # fmt: skip


def test_the_reconciler_cannot_send_a_tool_call() -> None:
    """M2.2: recovery never sends a call. Its modules import no tool, MCP or model gateway code,
    and no tool task is on the re-publication list."""
    for path, text in _sources().items():
        if path.startswith("modules/dispatch/") or path == "tasks/dispatch.py":
            imports = [ln for ln in text.splitlines() if ln.startswith(("from ", "import "))]
            for banned in ("tools", "mcp", "gateway", "llm", "runner"):
                assert not [ln for ln in imports if banned in ln], (path, banned)
    assert not [t for t in dispatch_tasks.RECOVERABLE_TASKS if "tool" in t or "mcp" in t]


@pytest.mark.parametrize("purpose", [SystemPurpose.SYSTEM_DISPATCH, SystemPurpose.TASK_RECOVERY])
def test_a_user_or_api_key_context_can_never_carry_a_dispatch_purpose(
    purpose: SystemPurpose,
) -> None:
    tenant, user = uuid.uuid4(), uuid.uuid4()
    with pytest.raises(ValueError, match="elevated"):
        TenantContext(tenant, user_id=user, purpose=purpose)
    with pytest.raises(ValueError, match="elevated"):
        TenantContext(tenant, actor_type=ActorType.API_KEY, purpose=purpose)
    with pytest.raises(ValueError, match="never carries a user_id"):
        TenantContext(tenant, user_id=user, actor_type=PURPOSE_ACTORS[purpose], purpose=purpose)
    with pytest.raises(ValueError, match="not valid for"):
        TenantContext(tenant, actor_type=ActorType.OPERATOR, purpose=purpose)


@pytest.mark.parametrize("purpose", [SystemPurpose.SYSTEM_DISPATCH, SystemPurpose.TASK_RECOVERY])
def test_no_tenant_task_can_be_declared_with_a_dispatch_purpose(purpose: SystemPurpose) -> None:
    with pytest.raises(ValueError, match="not a reviewed task purpose"):
        tenant_task(
            name="nexus.tenant.test.dispatch_probe", purpose=purpose, enqueue_permission=None
        )


def test_a_principal_can_enqueue_neither_the_system_tasks_nor_the_recovery_task() -> None:
    for task in (dispatch_tasks.scheduler_tick, dispatch_tasks.recover_tasks):
        with pytest.raises(TypeError, match="not a tenant task"):
            enqueue_tenant_task(task, None)  # type: ignore[arg-type]
    with pytest.raises(PermissionError, match="cannot be enqueued by a principal"):
        enqueue_tenant_task(eval_tasks.recover_evaluation, None, run_id="x")  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["purpose", "tenant_id", "actor_type", "user_id"])
def test_a_task_payload_cannot_carry_a_purpose_or_an_identity(key: str) -> None:
    with pytest.raises(ValueError, match="reserved"):
        enqueue_tenant_task(agent_tasks.run_agent, None, **{key: "system.dispatch"})  # type: ignore[arg-type]


def test_a_tenant_task_message_for_the_platform_tenant_is_rejected() -> None:
    with pytest.raises(TenantTaskRejected):
        parse_tenant_id(str(uuid.UUID(int=0)))
