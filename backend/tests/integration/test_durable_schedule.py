# ruff: noqa: F811 - pytest fixtures imported from the shared ingestion test module
"""Milestone 5: the durable schedule (migration 0029) and the tick that drives it.

Database-level tests run the production :class:`Scheduler` against a disposable PostgreSQL
(``nexus_app``, platform context); time is moved by ageing rows (superuser). The end-to-end test
publishes real ticks through RabbitMQ to the in-process worker. Every test names its own jobs, so
the shared schedule of other tests never matters (a claim disables jobs it is not given).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from celery import Celery
from sqlalchemy.exc import DBAPIError

import nexus.tasks.dispatch as dispatch_tasks
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext, TenantDatabase
from nexus.modules.dispatch import repository as repo
from nexus.modules.dispatch.recovery import RecoveryReport, platform_context
from nexus.modules.dispatch.schedule import JobSpec, Scheduler
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import superuser
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401


def jobs(*specs: tuple[str, int, int]) -> list[JobSpec]:
    return [JobSpec(name, "nexus.system.recover_tasks", interval, runtime)
            for name, interval, runtime in specs]  # fmt: skip


def name() -> str:
    return f"t-{uuid.uuid4().hex[:10]}"


async def su(pg: PostgresInfo, statement: str, *args: Any) -> list[dict[str, Any]]:
    async with superuser(pg) as conn:
        return [dict(r) for r in await conn.fetch(statement, *args)]


async def job_row(pg: PostgresInfo, job: str) -> dict[str, Any]:
    return (await su(pg, "SELECT * FROM scheduled_jobs WHERE name = $1", job))[0]


async def runs(pg: PostgresInfo, job: str) -> list[dict[str, Any]]:
    return await su(pg, "SELECT * FROM scheduled_job_runs WHERE job = $1 ORDER BY claimed_at", job)


async def claim(app_db: TenantDatabase, specs: list[JobSpec], owner: str = "a") -> list[Any]:
    async with app_db.scoped(platform_context()) as session:
        return await repo.schedule_claim(session, [s.as_dict() for s in specs], owner=owner,
                                         lease=60)  # fmt: skip


def scheduler(app_db: TenantDatabase, owner: str = "test") -> Scheduler:
    return Scheduler(app_db, owner=owner, dispatch_lease=60)


# ================================================================== claiming


async def test_a_due_job_is_claimed_once_and_its_definition_synced(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    first = await claim(app_db, jobs((job, 60, 30)))
    assert [(r.job, r.catch_up) for r in first] == [(job, 0)]  # new jobs are due at once
    assert await claim(app_db, jobs((job, 60, 30))) == []  # active run + not due: nothing
    row = await job_row(migrated_postgres, job)
    assert (row["enabled"], row["interval_seconds"], row["max_runtime_seconds"]) == (True, 60, 30)
    assert row["next_run_at"] - (await runs(migrated_postgres, job))[0]["scheduled_for"] == (
        timedelta(seconds=60)
    )
    # A shortened interval takes effect at once (next run no later than now + new interval).
    await claim(app_db, jobs((job, 10, 30)))
    row = await job_row(migrated_postgres, job)
    now = (await su(migrated_postgres, "SELECT clock_timestamp() AS t"))[0]["t"]
    assert row["interval_seconds"] == 10
    assert row["next_run_at"] <= now + timedelta(seconds=10)


async def test_concurrent_schedulers_claim_each_due_job_once(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    a, b = name(), name()
    specs = jobs((a, 60, 30), (b, 60, 30))
    await claim(app_db, specs)  # define both (and claim them)
    for job in (a, b):  # finish those runs and make both due again
        for r in await runs(migrated_postgres, job):
            await su(migrated_postgres, "UPDATE scheduled_job_runs SET status = 'succeeded', "
                     "finished_at = clock_timestamp() WHERE id = $1", r["id"])  # fmt: skip
        await su(migrated_postgres, "UPDATE scheduled_jobs SET next_run_at = clock_timestamp() "
                 "- interval '1 second' WHERE name = $1", job)  # fmt: skip

    claimed = await asyncio.gather(*(claim(app_db, specs, owner=f"s{i}") for i in range(6)))
    flat = sorted(r.job for batch in claimed for r in batch)
    assert flat == sorted([a, b])  # each job exactly once across six schedulers
    for job in (a, b):
        active = [r for r in await runs(migrated_postgres, job) if r["status"] == "claimed"]
        assert len(active) == 1


async def test_the_unique_index_refuses_a_second_active_run_whatever_the_code_does(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    await claim(app_db, jobs((job, 60, 30)))
    with pytest.raises(Exception, match="ux_scheduled_job_runs_active"):
        await su(migrated_postgres, "INSERT INTO scheduled_job_runs (id, job, scheduled_for, "
                 "status, claimed_by, lease_until) VALUES (gen_random_uuid(), $1, "
                 "clock_timestamp(), 'claimed', 'rogue', clock_timestamp())", job)  # fmt: skip


# ================================================================== downtime and catch-up


async def test_after_downtime_a_job_runs_once_and_the_missed_intervals_are_counted(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    sched = scheduler(app_db)
    published: list[Any] = []

    async def publish(run: repo.ClaimedRun) -> None:
        published.append(run)

    await sched.tick(jobs((job, 60, 30)), publish)
    (first,) = published
    assert await sched.start(first.run_id)
    assert await sched.finish(first.run_id)
    # The scheduler is down for 10.5 intervals.
    await su(migrated_postgres, "UPDATE scheduled_jobs SET next_run_at = clock_timestamp() "
             "- interval '630 seconds' WHERE name = $1", job)  # fmt: skip
    published.clear()
    await sched.tick(jobs((job, 60, 30)), publish)
    (catch_up,) = published
    assert catch_up.catch_up == 10
    row = await job_row(migrated_postgres, job)
    now = (await su(migrated_postgres, "SELECT clock_timestamp() AS t"))[0]["t"]
    assert row["missed_runs"] == 10
    assert now < row["next_run_at"] <= now + timedelta(seconds=60)  # aligned, in the future
    published.clear()
    await sched.tick(jobs((job, 60, 30)), publish)
    assert published == []  # bounded: one catch-up run, not ten


# ================================================================== lost and abandoned runs


async def test_a_run_whose_message_never_started_is_lost_reclaimed_and_its_late_message_ignored(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    sched = scheduler(app_db)
    published: list[repo.ClaimedRun] = []

    async def publish(run: repo.ClaimedRun) -> None:
        published.append(run)

    async def broker_down(run: repo.ClaimedRun) -> None:
        raise ConnectionError("broker unavailable")

    # The tick claims the job, then cannot publish it (or the message vanished): `claimed`.
    assert (await sched.tick(jobs((job, 60, 30)), broker_down))["publish_failed"] == [job]
    (lost,) = await runs(migrated_postgres, job)
    assert lost["status"] == "claimed"
    await su(migrated_postgres, "UPDATE scheduled_job_runs SET lease_until = clock_timestamp() "
             "- interval '1 second' WHERE id = $1", lost["id"])  # fmt: skip
    await su(migrated_postgres, "UPDATE scheduled_jobs SET next_run_at = clock_timestamp() "
             "WHERE name = $1", job)  # fmt: skip

    await sched.tick(jobs((job, 60, 30)), publish)
    statuses = [r["status"] for r in await runs(migrated_postgres, job)]
    assert statuses == ["lost", "published"]
    assert (await job_row(migrated_postgres, job))["last_status"] == "lost"
    # The lost run's message finally arrives: it must not run.
    assert await sched.start(lost["id"]) is False
    assert await sched.start(published[0].run_id) is True
    assert await sched.start(published[0].run_id) is False  # a duplicate delivery


async def test_a_run_past_its_maximum_runtime_is_abandoned_and_the_job_claimed_again(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    sched = scheduler(app_db)
    published: list[repo.ClaimedRun] = []

    async def publish(run: repo.ClaimedRun) -> None:
        published.append(run)

    await sched.tick(jobs((job, 60, 30)), publish)
    assert await sched.start(published[0].run_id)
    # The job's worker died mid-run (or hangs): its lease (max runtime) lapses.
    await su(migrated_postgres, "UPDATE scheduled_job_runs SET lease_until = clock_timestamp() "
             "- interval '1 second' WHERE id = $1", published[0].run_id)  # fmt: skip
    await su(migrated_postgres, "UPDATE scheduled_jobs SET next_run_at = clock_timestamp() "
             "WHERE name = $1", job)  # fmt: skip
    await sched.tick(jobs((job, 60, 30)), publish)

    assert [r["status"] for r in await runs(migrated_postgres, job)] == ["abandoned", "published"]
    assert await sched.finish(published[0].run_id) is False  # the old run can't finish late


async def test_run_outcomes_are_recorded_on_the_job(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    sched = scheduler(app_db)
    published: list[repo.ClaimedRun] = []

    async def publish(run: repo.ClaimedRun) -> None:
        published.append(run)

    await sched.tick(jobs((job, 60, 30)), publish)
    run_id = published[0].run_id
    assert await sched.start(run_id)
    assert await sched.finish(run_id, error=TimeoutError("db at 10.0.0.1 password=x")) is True
    (run,) = await runs(migrated_postgres, job)
    assert (run["status"], run["error"]) == ("failed", "TimeoutError")  # class name only
    row = await job_row(migrated_postgres, job)
    assert (row["last_status"], row["last_run_id"]) == ("failed", run_id)
    assert await sched.finish(run_id) is False  # finished once


async def test_a_job_no_longer_configured_is_disabled_and_due_again_when_configured(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    keep, drop = name(), name()
    await claim(app_db, jobs((keep, 60, 30), (drop, 60, 30)))
    await claim(app_db, jobs((keep, 60, 30)))
    assert (await job_row(migrated_postgres, drop))["enabled"] is False
    for r in await runs(migrated_postgres, drop):  # its earlier run finished meanwhile
        await su(migrated_postgres, "UPDATE scheduled_job_runs SET status = 'succeeded', "
                 "finished_at = clock_timestamp() WHERE id = $1", r["id"])  # fmt: skip
    again = await claim(app_db, jobs((keep, 60, 30), (drop, 60, 30)))
    assert [r.job for r in again] == [drop]  # re-enabled: due at once


# ================================================================== observability and boundary


async def test_the_status_shows_each_job_and_the_schedule_is_platform_only(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    job = name()
    sched = scheduler(app_db)

    async def publish(run: repo.ClaimedRun) -> None:
        return None

    await sched.tick(jobs((job, 60, 30)), publish)
    status = {r["name"]: r for r in await sched.status()}
    assert status[job]["active_status"] == "published"
    assert status[job]["enabled"] is True

    workspace = TenantContext(uuid.uuid4(), actor_type=ActorType.TASK,
                              purpose=SystemPurpose.TASK_RECOVERY)  # fmt: skip
    with pytest.raises(DBAPIError, match="platform context"):
        async with app_db.scoped(workspace) as session:
            await repo.schedule_claim(session, [], owner="x", lease=60)


# ================================================================== end to end (broker, worker)


@pytest.fixture
def stub_reconciler(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The in-process worker's reconciler pass, replaced: only the schedule is under test here
    (work left by other tests in the shared database is never re-published)."""
    passes: list[int] = []

    class Stub:
        async def run(self) -> RecoveryReport:
            passes.append(1)
            return RecoveryReport()

    monkeypatch.setattr(dispatch_tasks, "reconciler", lambda *a, **k: Stub())
    return passes


def test_duplicate_ticks_through_the_broker_run_the_recovery_job_once(
    worker_app: Celery, stub_reconciler: list[int], migrated_postgres: PostgresInfo
) -> None:
    async def reset() -> None:
        # Due now, no active run: as after a scheduler outage.
        await su(migrated_postgres, "UPDATE scheduled_job_runs SET status = 'lost', "
                 "finished_at = clock_timestamp() WHERE job = 'task-recovery' "
                 "AND status IN ('claimed', 'published', 'running')")  # fmt: skip
        await su(migrated_postgres, "UPDATE scheduled_jobs SET next_run_at = clock_timestamp() "
                 "WHERE name = 'task-recovery'")  # fmt: skip

    asyncio.run(reset())
    ticks = [worker_app.send_task(dispatch_tasks.TICK_TASK) for _ in range(3)]  # three beats
    results = [t.get(timeout=60) for t in ticks]
    published = [job for r in results for job in r["published"]]
    assert published.count("task-recovery") == 1

    async def recovery_runs() -> list[dict[str, Any]]:
        return await su(migrated_postgres, "SELECT * FROM scheduled_job_runs WHERE job = "
                        "'task-recovery' ORDER BY claimed_at DESC LIMIT 1")  # fmt: skip

    for _ in range(150):
        latest = asyncio.run(recovery_runs())[0]
        if latest["status"] == "succeeded":
            break
        asyncio.run(asyncio.sleep(0.2))
    assert latest["status"] == "succeeded", latest
    assert stub_reconciler == [1]  # one pass, however many ticks
    # The same run's message delivered again does nothing.
    dup = worker_app.send_task(dispatch_tasks.RECOVER_TASK,
                               kwargs={"schedule_run_id": str(latest["id"])})  # fmt: skip
    assert dup.get(timeout=60) == {"status": "skipped", "reason": "superseded"}
    assert stub_reconciler == [1]


# ================================================================== crash boundaries of a tick


async def test_a_tick_that_dies_after_publishing_and_before_recording_runs_the_job_once(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    """Milestone 5 follow-up. The tick claimed the job and its message reached the broker, then
    the process died before marking the run ``published``. The run is still ``claimed``: no other
    tick can claim the job, the message starts the run from ``claimed``, and a redelivery of that
    message does nothing."""
    job = name()
    sched = scheduler(app_db)
    (claimed,) = [r for r in await claim(app_db, jobs((job, 60, 30))) if r.job == job]
    (row,) = await runs(migrated_postgres, job)
    assert (row["status"], row["published_at"]) == ("claimed", None)

    assert [r for r in await claim(app_db, jobs((job, 60, 30)), owner="b") if r.job == job] == []
    assert await sched.start(claimed.run_id) is True
    assert await sched.start(claimed.run_id) is False  # the message delivered again
    assert await sched.finish(claimed.run_id) is True
    assert await sched.finish(claimed.run_id) is False
    (row,) = await runs(migrated_postgres, job)
    assert (row["status"], row["published_at"]) == ("succeeded", None)
    assert (await job_row(migrated_postgres, job))["last_status"] == "succeeded"


async def test_a_job_that_dies_while_running_is_abandoned_and_its_late_finish_is_ignored(
    app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    """The worker running a job dies (no finish is ever recorded). Past the job's maximum runtime
    the run is ``abandoned`` and the job claimed again; if the dead worker's finish arrives after
    all, it changes nothing."""
    job = name()
    sched = scheduler(app_db)
    (first,) = [r for r in await claim(app_db, jobs((job, 60, 30))) if r.job == job]
    assert await sched.start(first.run_id) is True
    await su(migrated_postgres, "UPDATE scheduled_job_runs SET lease_until = clock_timestamp() "
             "- interval '1 second' WHERE id = $1", first.run_id)  # fmt: skip
    await su(migrated_postgres, "UPDATE scheduled_jobs SET next_run_at = clock_timestamp() "
             "WHERE name = $1", job)  # fmt: skip

    (second,) = [r for r in await claim(app_db, jobs((job, 60, 30))) if r.job == job]
    assert second.run_id != first.run_id
    assert await sched.finish(first.run_id) is False
    assert await sched.start(first.run_id) is False
    statuses = {r["id"]: r["status"] for r in await runs(migrated_postgres, job)}
    assert statuses == {first.run_id: "abandoned", second.run_id: "claimed"}
