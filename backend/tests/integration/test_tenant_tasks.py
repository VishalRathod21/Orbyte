"""Step 8: tenant tasks end to end (real RabbitMQ, Redis result backend, PostgreSQL as nexus_app).

The worker runs in-process (``solo`` pool) with a ONE-connection database pool, so every task
reuses the same pooled connection: context leaks between tasks would be visible.

Forged or malformed messages are published with ``send_task`` (bypassing ``enqueue_tenant_task``)
to prove the *execution* boundary holds on its own.
"""

from __future__ import annotations

import asyncio
import gc
import json
import time
import uuid
from collections.abc import Iterator
from typing import Any

import asyncpg
import pytest
import redis
from celery import Celery
from celery.contrib.testing.worker import start_worker
from kombu import Connection, Queue
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from nexus.core.async_runner import runner
from nexus.core.security.principal import Principal
from nexus.core.tenancy import SystemPurpose, TenantDatabase
from nexus.tasks.base import worker_container
from nexus.tasks.tenancy import (
    TenantTaskContext,
    TransientTaskError,
    enqueue_tenant_task,
    tenant_task,
)
from nexus.worker import create_celery_app, declare_dead_letter_topology
from tests.integration.conftest import PostgresInfo, S3Info, s3_settings
from tests.integration.helpers import Org, create_org

TASK_REDIS_DB = 4
P = SystemPurpose.TASK_TENANT_DIAGNOSTIC
LEASE = 6  # F1: the lock lease of this module's worker (seconds)


# ---------------------------------------------------------------------------- test-only tasks


@tenant_task(name="nexus.tenant.tests.probe", purpose=P, enqueue_permission="tenant:read")
async def probe(ctx: TenantTaskContext, other_tenant: str) -> dict[str, Any]:
    """Tries every way to reach another tenant from inside a task."""
    other = uuid.UUID(other_tenant)
    async with ctx.transaction() as s:

        async def one(sql: str, **params: Any) -> Any:
            return (await s.execute(text(sql), params)).scalar()

        found = {
            "ctx_tenant": str(await one("SELECT nexus_ctx_tenant()")),
            "ctx_user": await one("SELECT nexus_ctx_user()::text"),
            "own_tenant_rows": await one("SELECT count(*) FROM tenants"),
            "other_tenant_rows": await one("SELECT count(*) FROM tenants WHERE id = :o", o=other),
            "other_memberships": await one(
                "SELECT count(*) FROM memberships WHERE tenant_id = :o", o=other
            ),
            "other_audit": await one(
                "SELECT count(*) FROM audit_log WHERE tenant_id = :o", o=other
            ),
            "other_keys": await one("SELECT count(*) FROM api_keys WHERE tenant_id = :o", o=other),
            "other_updated": (
                await s.execute(
                    text("UPDATE tenants SET name = 'pwned' WHERE id = :o"), {"o": other}
                )
            ).rowcount,  # type: ignore[attr-defined]
        }
    denied: dict[str, str] = {}
    attempts = {
        "insert_other_audit": (
            "INSERT INTO audit_log (id, tenant_id, actor_type, action, outcome) "
            "VALUES (gen_random_uuid(), :o, 'task', 'task.probe', 'success')",
            {"o": other},
        ),
        "join_own_tenant": (
            "INSERT INTO memberships (id, tenant_id, user_id, role_id) SELECT gen_random_uuid(), "
            "nexus_ctx_tenant(), u.id, '00000000-0000-7000-8000-000000000101' FROM users u LIMIT 1",
            {},
        ),
    }
    for label, (sql, params) in attempts.items():
        try:
            async with ctx.transaction() as s:
                await s.execute(text(sql), params)
            denied[label] = "ALLOWED"
        except DBAPIError as exc:
            denied[label] = getattr(exc.orig, "sqlstate", "?") or "?"
    return {**found, "denied": denied}


@tenant_task(
    name="nexus.tenant.tests.counter", purpose=P, enqueue_permission="tenant:read",
    retry_backoff_seconds=1,
)  # fmt: skip
async def counter(ctx: TenantTaskContext, marker: str) -> dict[str, Any]:
    container = await worker_container()
    n = await container.redis.incr(f"tests:counter:{marker}")
    return {"executions": int(n), "tenant": str(ctx.tenant_id), "attempt": ctx.attempt}


@tenant_task(
    name="nexus.tenant.tests.flaky", purpose=P, enqueue_permission=None, retry_backoff_seconds=0
)
async def flaky(ctx: TenantTaskContext, marker: str, fail_times: int) -> dict[str, Any]:
    container = await worker_container()
    n = int(await container.redis.incr(f"tests:flaky:{marker}"))
    if n <= fail_times:
        raise TransientTaskError(f"transient failure {n}")
    async with ctx.transaction() as s:
        tenant = (await s.execute(text("SELECT nexus_ctx_tenant()"))).scalar()
    return {"calls": n, "attempt": ctx.attempt, "tenant": str(tenant)}


@tenant_task(
    name="nexus.tenant.tests.leased", purpose=P, enqueue_permission="tenant:read",
    retry_backoff_seconds=1, lock_ttl_seconds=60, leased=True,
)  # fmt: skip
async def leased(ctx: TenantTaskContext, marker: str, seconds: float) -> dict[str, Any]:
    """F1: a leased task that works for ``seconds``; records how many ran at once."""
    container = await worker_container()
    return await _leased_body(container.redis, marker, seconds, ctx.attempt)


async def _leased_body(client: Any, marker: str, seconds: float, attempt: int) -> dict[str, Any]:
    running = await client.incr(f"tests:leased:{marker}:running")
    await client.rpush(f"tests:leased:{marker}:concurrency", running)
    try:
        await asyncio.sleep(seconds)
        done = await client.incr(f"tests:leased:{marker}:done")
    finally:
        await client.decr(f"tests:leased:{marker}:running")
    return {"executions": int(done), "attempt": attempt}


@tenant_task(
    name="nexus.tenant.tests.leased_flaky", purpose=P, enqueue_permission="tenant:read",
    retry_backoff_seconds=0, lock_ttl_seconds=60, leased=True,
)  # fmt: skip
async def leased_flaky(
    ctx: TenantTaskContext, marker: str, fail_times: int, kind: str = "transient"
) -> dict[str, Any]:
    """Post-F1: a leased task whose body fails transiently ``fail_times`` times, either with
    ``TransientTaskError`` or with a lost database connection (``OperationalError``)."""
    container = await worker_container()
    n = int(await container.redis.incr(f"tests:leased_flaky:{marker}"))
    if n <= fail_times:
        if kind == "database":
            raise OperationalError("SELECT 1", {}, ConnectionResetError("connection lost"))
        raise TransientTaskError(f"transient failure {n}")
    return {"calls": n, "attempt": ctx.attempt}


@tenant_task(
    name="nexus.tenant.tests.leased_short", purpose=P, enqueue_permission="tenant:read",
    lock_ttl_seconds=12, leased=True,
)  # fmt: skip
async def leased_short(ctx: TenantTaskContext, marker: str) -> dict[str, Any]:
    """Post-F1: a leased task whose longest legitimate hold is 12 s (max_waits = 12/6 + 1 = 3)."""
    container = await worker_container()
    await container.redis.incr(f"tests:leased_short:{marker}")
    return {"attempt": ctx.attempt}


@tenant_task(name="nexus.tenant.tests.explode", purpose=P, enqueue_permission=None, max_retries=0)
async def explode(ctx: TenantTaskContext) -> None:
    """A partial write, then a crash: the write must roll back with the transaction."""
    async with ctx.transaction() as s:
        await s.execute(
            text('UPDATE tenants SET settings = \'{"half": "done"}\' WHERE id = nexus_ctx_tenant()')
        )
        raise RuntimeError("crash after a partial write")


# ---------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def celery_app(
    rabbitmq_url: str, redis_url: str, migrated_postgres: PostgresInfo, s3: S3Info
) -> Iterator[Celery]:
    settings = s3_settings(
        s3,
        database_url=migrated_postgres.app_url,
        database_pool_size=1,  # every task reuses ONE pooled connection
        database_max_overflow=0,
        redis_url=f"{redis_url}/{TASK_REDIS_DB}",
        celery_broker_url=rabbitmq_url,
        celery_result_backend=f"{redis_url}/1",
        task_lock_lease_seconds=LEASE,  # F1: leased test tasks below
    )
    app = create_celery_app(settings)
    app.loader.import_default_modules()
    import celery.contrib.testing.tasks  # noqa: F401  (registers celery.ping for start_worker)

    declare_dead_letter_topology(app)
    try:
        with start_worker(app, pool="solo", perform_ping_check=True, shutdown_timeout=30):
            yield app
            gc.collect()  # see _release_result_subscriptions
    finally:
        runner.close()


@pytest.fixture(autouse=True)
def _release_result_subscriptions() -> Iterator[None]:
    """Collect this test's AsyncResults while Redis is still up.

    Every published task subscribes to its result channel on the Redis result backend. Results
    for messages that are deliberately dead-lettered never complete, and they sit in reference
    cycles. If they're only collected at interpreter shutdown, ``AsyncResult.__del__`` tries to
    unsubscribe from a Redis container that's already gone. Celery then retries for about 50 s
    and raises an unraisable exception, so pytest exits 1 although every test passed.
    """
    yield
    gc.collect()


@pytest.fixture
def task_redis(redis_url: str) -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(f"{redis_url}/{TASK_REDIS_DB}")
    client.flushdb()
    yield client
    client.close()


@pytest.fixture
async def orgs(app_db: TenantDatabase) -> tuple[Org, Org]:
    return await create_org(app_db, "ta"), await create_org(app_db, "tb")


def _get(result: Any, timeout: float = 60) -> Any:
    return result.get(timeout=timeout)


async def _await(result: Any, wait: float = 60) -> Any:
    return await asyncio.to_thread(_get, result, wait)


def _principal(org: Org, permissions: frozenset[str] = frozenset({"tenant:read"})) -> Principal:
    return Principal.for_user_session(
        tenant_id=org.tenant_id, user_id=org.owner_id, membership_id=uuid.uuid4(),
        session_id=org.session_id, role="owner", role_rank=100, role_permissions=permissions,
    )  # fmt: skip


def _dead_lettered(app: Celery, task_id: str, timeout: float = 20) -> dict[str, Any]:
    with Connection(app.conf.broker_url) as conn:
        dlq = Queue("dlq.default", channel=conn.default_channel)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = dlq.get(no_ack=True)
            if message is None:
                time.sleep(0.2)
                continue
            if message.headers.get("id") == task_id:
                return dict(message.headers)
    raise AssertionError(f"task {task_id} was not dead-lettered")


async def _task_audit(owner_conn: asyncpg.Connection, tenant: uuid.UUID | None) -> list[Any]:
    async with owner_conn.transaction():
        if tenant is None:
            await owner_conn.execute("ALTER TABLE audit_log NO FORCE ROW LEVEL SECURITY")
            rows = await owner_conn.fetch(
                "SELECT details::text AS details, actor_type, resource_id FROM audit_log "
                "WHERE tenant_id IS NULL AND action = 'task.rejected'"
            )
            await owner_conn.execute("ALTER TABLE audit_log FORCE ROW LEVEL SECURITY")
            return list(rows)
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant))
        return list(
            await owner_conn.fetch(
                "SELECT details::text AS details, actor_type, actor_id, resource_id "
                "FROM audit_log WHERE action = 'task.rejected'"
            )
        )


# ---------------------------------------------------------------------------- happy path


async def test_diagnostic_runs_in_its_tenant_only(
    celery_app: Celery, orgs: tuple[Org, Org]
) -> None:
    a, b = orgs
    from nexus.tasks.tenant import tenant_diagnostic

    result = await _await(enqueue_tenant_task(tenant_diagnostic, _principal(a)))
    assert result == {"tenant_id": str(a.tenant_id), "slug": a.slug, "active_members": 1,
                      "attempt": 0}  # fmt: skip
    other = await _await(enqueue_tenant_task(tenant_diagnostic, _principal(b)))
    assert other["tenant_id"] == str(b.tenant_id)
    assert other["slug"] == b.slug


async def test_a_task_cannot_read_or_mutate_another_tenant(
    celery_app: Celery, orgs: tuple[Org, Org], owner_conn: asyncpg.Connection
) -> None:
    a, b = orgs
    found = await _await(enqueue_tenant_task(probe, _principal(a), other_tenant=str(b.tenant_id)))
    assert found["ctx_tenant"] == str(a.tenant_id)
    assert found["ctx_user"] is None  # never a user identity
    assert found["own_tenant_rows"] == 1
    for key in ("other_tenant_rows", "other_memberships", "other_audit", "other_keys",
                "other_updated"):  # fmt: skip
        assert found[key] == 0, key
    assert found["denied"] == {"insert_other_audit": "42501", "join_own_tenant": "42501"}
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(b.tenant_id))
        assert (
            await owner_conn.fetchval("SELECT name FROM tenants WHERE id = $1", b.tenant_id)
            != "pwned"
        )


# ---------------------------------------------------------------------------- execution boundary


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({}, "missing_or_invalid_tenant_id"),
        ({"tenant_id": "not-a-uuid"}, "missing_or_invalid_tenant_id"),
        ({"tenant_id": 12345}, "missing_or_invalid_tenant_id"),
        ({"tenant_id": str(uuid.UUID(int=0))}, "missing_or_invalid_tenant_id"),
        ({"tenant_id": "{" + str(uuid.uuid4()) + "}"}, "missing_or_invalid_tenant_id"),
        ({"tenant_id": str(uuid.uuid4()).upper()}, "missing_or_invalid_tenant_id"),
        ({"tenant_id": str(uuid.uuid4())}, "unknown_tenant"),
    ],
)
async def test_missing_malformed_or_unknown_tenants_are_dead_lettered(
    celery_app: Celery, owner_conn: asyncpg.Connection, kwargs: dict[str, Any], reason: str
) -> None:
    """Refused before any tenant data is touched; dead-lettered; audited tenant-less."""
    sent = celery_app.send_task("nexus.tenant.diagnostic", kwargs=kwargs)
    headers = await asyncio.to_thread(_dead_lettered, celery_app, sent.id)
    assert headers["task"] == "nexus.tenant.diagnostic"
    rows = [r for r in await _task_audit(owner_conn, None) if r["resource_id"] == sent.id]
    assert len(rows) == 1
    assert json.loads(rows[0]["details"]) == {"task": "nexus.tenant.diagnostic", "reason": reason}
    assert rows[0]["actor_type"] == "task"


async def test_rejections_are_audited_without_touching_tenant_data(
    celery_app: Celery, orgs: tuple[Org, Org], owner_conn: asyncpg.Connection
) -> None:
    a, _ = orgs
    unknown = celery_app.send_task(
        "nexus.tenant.diagnostic", kwargs={"tenant_id": str(uuid.uuid4())}
    )
    forged = celery_app.send_task(
        "nexus.tenant.diagnostic",
        kwargs={"tenant_id": str(a.tenant_id), "user_id": str(a.owner_id)},
    )
    positional = celery_app.send_task("nexus.tenant.diagnostic", args=[str(a.tenant_id)])
    for sent in (unknown, forged, positional):
        await asyncio.to_thread(_dead_lettered, celery_app, sent.id)
    tenantless = {
        r["resource_id"]: json.loads(r["details"]) for r in await _task_audit(owner_conn, None)
    }
    assert tenantless[unknown.id]["reason"] == "unknown_tenant"
    in_tenant = {r["resource_id"]: r for r in await _task_audit(owner_conn, a.tenant_id)}
    assert json.loads(in_tenant[forged.id]["details"]) == {
        "task": "nexus.tenant.diagnostic", "reason": "reserved_or_invalid_payload_key",
    }  # fmt: skip
    assert in_tenant[forged.id]["actor_type"] == "task"
    assert in_tenant[forged.id]["actor_id"] is None


async def test_suspended_tenant_fails_closed(
    celery_app: Celery, orgs: tuple[Org, Org], owner_conn: asyncpg.Connection
) -> None:
    a, _ = orgs
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(a.tenant_id))
        await owner_conn.execute(
            "UPDATE tenants SET status = 'suspended' WHERE id = $1", a.tenant_id
        )
    sent = celery_app.send_task("nexus.tenant.diagnostic", kwargs={"tenant_id": str(a.tenant_id)})
    await asyncio.to_thread(_dead_lettered, celery_app, sent.id)
    rows = {
        r["resource_id"]: json.loads(r["details"])
        for r in await _task_audit(owner_conn, a.tenant_id)
    }
    assert rows[sent.id]["reason"] == "tenant_inactive"


# ---------------------------------------------------------------------------- retries & failures


async def test_transient_failures_are_retried_with_fresh_context(
    celery_app: Celery, orgs: tuple[Org, Org]
) -> None:
    a, _ = orgs
    marker = uuid.uuid4().hex
    result = celery_app.send_task(
        "nexus.tenant.tests.flaky",
        kwargs={"tenant_id": str(a.tenant_id), "marker": marker, "fail_times": 2},
    )
    outcome = await _await(result)
    assert outcome == {"calls": 3, "attempt": 2, "tenant": str(a.tenant_id)}


async def test_retries_are_bounded(celery_app: Celery, orgs: tuple[Org, Org]) -> None:
    a, _ = orgs
    result = celery_app.send_task(
        "nexus.tenant.tests.flaky",
        kwargs={"tenant_id": str(a.tenant_id), "marker": uuid.uuid4().hex, "fail_times": 99},
    )
    with pytest.raises(TransientTaskError):
        await _await(result)
    assert result.state == "FAILURE"


async def test_failed_task_rolls_back_and_leaks_no_context(
    celery_app: Celery, orgs: tuple[Org, Org], owner_conn: asyncpg.Connection
) -> None:
    """Crash mid-transaction in tenant A, then run tenant B on the SAME pooled connection."""
    a, b = orgs
    crashed = celery_app.send_task(
        "nexus.tenant.tests.explode", kwargs={"tenant_id": str(a.tenant_id)}
    )
    with pytest.raises(RuntimeError, match="partial write"):
        await _await(crashed)
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(a.tenant_id))
        settings = await owner_conn.fetchval("SELECT settings::text FROM tenants WHERE id = $1",
                                             a.tenant_id)  # fmt: skip
    assert json.loads(settings) == {}  # the partial write rolled back
    queued = enqueue_tenant_task(probe, _principal(b), other_tenant=str(a.tenant_id))
    after = await _await(queued)
    assert after["ctx_tenant"] == str(b.tenant_id)
    assert after["ctx_user"] is None
    assert after["other_tenant_rows"] == 0


# ---------------------------------------------------------------------------- duplicates


def _count(client: redis.Redis, marker: str) -> int:
    value = client.get(f"tests:counter:{marker}")
    return int(value) if isinstance(value, bytes | str) else 0


async def test_duplicate_delivery_runs_the_body_once(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    a, b = orgs
    marker = uuid.uuid4().hex
    first = enqueue_tenant_task(counter, _principal(a), idempotency_key="job-1", marker=marker)
    second = enqueue_tenant_task(counter, _principal(a), idempotency_key="job-1", marker=marker)
    one, two = await _await(first), await _await(second)
    assert one == two  # the duplicate replays the recorded result
    assert one["executions"] == 1
    assert _count(task_redis, marker) == 1
    # Keys are namespaced per tenant: the same key in tenant B is a different job.
    other = await _await(
        enqueue_tenant_task(counter, _principal(b), idempotency_key="job-1", marker=marker)
    )
    assert other["executions"] == 2
    assert other["tenant"] == str(b.tenant_id)
    # Without a key, at-least-once is the contract: each delivery runs.
    plain = await _await(enqueue_tenant_task(counter, _principal(a), marker=marker))
    assert plain["executions"] == 3


async def test_concurrent_duplicate_waits_for_the_lock(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = f"nexus:tt:{a.tenant_id}:nexus.tenant.tests.counter:job-2:lock"
    task_redis.set(lock, "held-by-another-delivery", ex=30)  # a concurrent run holds the lock
    result = enqueue_tenant_task(counter, _principal(a), idempotency_key="job-2", marker=marker)
    await asyncio.sleep(2.5)
    assert _count(task_redis, marker) == 0  # did not run unguarded
    task_redis.delete(lock)
    outcome = await _await(result)
    assert outcome["executions"] == 1
    assert outcome["attempt"] >= 1  # it was retried, not run concurrently


async def test_idempotency_keys_are_validated(celery_app: Celery, orgs: tuple[Org, Org]) -> None:
    a, _ = orgs
    sent = celery_app.send_task(
        "nexus.tenant.tests.counter",
        kwargs={"tenant_id": str(a.tenant_id), "marker": "x", "idempotency_key": "bad key!"},
    )
    await asyncio.to_thread(_dead_lettered, celery_app, sent.id)


# ---------------------------------------------------------------------------- F1: leased locks


def _leased_lock(org: Org, key: str) -> str:
    return f"nexus:tt:{org.tenant_id}:nexus.tenant.tests.leased:{key}:lock"


def _ints(client: redis.Redis, name: str) -> list[int]:
    values: list[Any] = client.lrange(name, 0, -1)  # type: ignore[assignment]
    return [int(v) for v in values]


async def _until_locked(client: redis.Redis, lock: str, limit: float = 30) -> None:
    for _ in range(int(limit / 0.05)):
        if client.get(lock) is not None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the lock was never taken")


async def test_a_crashed_holders_lease_expires_and_the_redelivery_runs(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    """A crashed delivery leaves its lock with at most one lease left and nobody renewing it.
    The redelivery waits for the lease to lapse, then runs (before F1: it gave up)."""
    a, _ = orgs
    marker = uuid.uuid4().hex
    task_redis.set(_leased_lock(a, "crash-1"), "token-of-a-dead-worker", ex=LEASE)
    started = time.monotonic()
    result = enqueue_tenant_task(
        leased, _principal(a), idempotency_key="crash-1", marker=marker, seconds=0.2
    )
    outcome = await _await(result, wait=LEASE * 4)
    assert outcome["executions"] == 1
    # Post-F1: lock waits are not transient attempts (the body saw none); that it waited for
    # the dead lease, not ran beside it, is shown by the elapsed time below.
    assert outcome["attempt"] == 0
    assert time.monotonic() - started >= LEASE - 1.5  # not before the dead lease lapsed
    assert task_redis.get(_leased_lock(a, "crash-1")) is None  # released after the run


async def test_a_live_holders_lease_is_never_taken_over(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    """A live holder renews its lease (as the wrapper does): the duplicate keeps waiting for as
    long as that goes on, never runs beside it, and never touches the holder's token."""
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = _leased_lock(a, "live-1")
    task_redis.set(lock, "token-of-a-live-worker", ex=LEASE)
    result = enqueue_tenant_task(
        leased, _principal(a), idempotency_key="live-1", marker=marker, seconds=0.2
    )
    renew_until = time.monotonic() + 3 * LEASE  # three full leases
    while time.monotonic() < renew_until:
        assert task_redis.get(lock) == b"token-of-a-live-worker"
        assert task_redis.get(f"tests:leased:{marker}:done") is None
        task_redis.expire(lock, LEASE)  # the holder's renewal
        await asyncio.sleep(1)
    assert task_redis.get(f"tests:leased:{marker}:done") is None
    task_redis.delete(lock)  # the holder finishes and releases
    outcome = await _await(result, wait=LEASE * 4)
    assert outcome["executions"] == 1
    # It never ran during three leases (checked above); waits are not transient attempts.
    assert outcome["attempt"] == 0


async def test_the_holder_keeps_its_lease_while_working_longer_than_the_lease(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = _leased_lock(a, "long-1")
    result = enqueue_tenant_task(
        leased, _principal(a), idempotency_key="long-1", marker=marker, seconds=2.5 * LEASE
    )
    await _until_locked(task_redis, lock)  # the body has started
    token = task_redis.get(lock)
    ttls: list[int] = []
    while task_redis.get(f"tests:leased:{marker}:done") is None:
        current = task_redis.get(lock)
        if current is not None:  # None only in the instant between the body's end and release
            assert current == token  # same owner throughout: never expired, never replaced
            ttls.append(int(task_redis.pttl(lock)))  # type: ignore[arg-type]
        await asyncio.sleep(0.25)
    outcome = await _await(result)
    assert outcome["executions"] == 1
    assert len(ttls) > 8
    assert min(ttls) > 0  # the key never lapsed although the body outlived two leases
    assert max(ttls) <= LEASE * 1000
    assert task_redis.get(lock) is None  # released


def _spec_and_ctx(org: Org) -> tuple[Any, Any]:
    from nexus.tasks.tenancy import TenantTaskContext as Ctx
    from nexus.tasks.tenancy import tenant_task_spec

    spec = tenant_task_spec("nexus.tenant.tests.leased")
    assert spec is not None
    assert spec.leased
    return spec, Ctx(org.tenant_id, spec.name, "direct", 0, P, None)  # type: ignore[arg-type]


def _deliver_directly(redis_url: str, org: Org, key: str, marker: str, seconds: float) -> Any:
    """One delivery through the framework's lock layer (``_run_once``), on its own event loop and
    Redis connection, as a worker thread would run it. Returns the result or the exception."""
    import redis.asyncio as aredis

    from nexus.tasks.tenancy import _run_once

    spec, ctx = _spec_and_ctx(org)

    async def go() -> Any:
        client = aredis.Redis.from_url(f"{redis_url}/{TASK_REDIS_DB}")
        try:
            return await _run_once(
                spec, ctx, key, client, lambda: _leased_body(client, marker, seconds, 0),
                lease_seconds=LEASE,
            )  # fmt: skip
        except Exception as exc:  # the outcome under test
            return exc
        finally:
            await client.aclose()

    return asyncio.run(go())


async def test_simultaneous_redeliveries_never_run_the_same_work_concurrently(
    orgs: tuple[Org, Org], task_redis: redis.Redis, redis_url: str
) -> None:
    """Two deliveries arrive the moment a crashed holder's lease lapses: exactly one runs."""
    from nexus.tasks.tenancy import LockBusy

    a, _ = orgs
    marker = uuid.uuid4().hex
    task_redis.set(_leased_lock(a, "twin-1"), "token-of-a-dead-worker", px=300)
    await asyncio.sleep(0.35)  # the dead lease has just lapsed
    outcomes = await asyncio.gather(*(
        asyncio.to_thread(_deliver_directly, redis_url, a, "twin-1", marker, 2.0)
        for _ in range(4)
    ))  # fmt: skip
    ran = [o for o in outcomes if isinstance(o, dict)]
    busy = [o for o in outcomes if isinstance(o, LockBusy)]
    assert len(ran) == 1, outcomes
    assert len(busy) == 3, outcomes
    assert all(0 < b.retry_in <= LEASE + 1 for b in busy)
    assert _ints(task_redis, f"tests:leased:{marker}:concurrency") == [1]  # never two at once
    # A later duplicate replays the recorded result without running the body again.
    again = await asyncio.to_thread(_deliver_directly, redis_url, a, "twin-1", marker, 2.0)
    assert again == ran[0]
    assert _ints(task_redis, f"tests:leased:{marker}:concurrency") == [1]


async def test_an_owner_that_loses_its_lease_stops_working(
    orgs: tuple[Org, Org], task_redis: redis.Redis, redis_url: str
) -> None:
    """Fencing: if the lock is no longer this owner's (here: replaced), it stops its body at the
    next renewal instead of carrying on beside the new holder, and leaves the new token alone."""
    from nexus.tasks.tenancy import LeaseLost

    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = _leased_lock(a, "fence-1")
    delivery = asyncio.create_task(
        asyncio.to_thread(_deliver_directly, redis_url, a, "fence-1", marker, 4.0 * LEASE)
    )
    await _until_locked(task_redis, lock)
    task_redis.set(lock, "token-of-the-new-holder", ex=LEASE * 4)
    replaced = time.monotonic()
    outcome = await delivery
    assert isinstance(outcome, LeaseLost), outcome
    assert time.monotonic() - replaced <= LEASE / 4 + 2  # stopped at the next renewal
    assert task_redis.get(f"tests:leased:{marker}:done") is None  # the body never completed
    assert task_redis.get(f"tests:leased:{marker}:running") == b"0"  # and is no longer running
    assert task_redis.get(lock) == b"token-of-the-new-holder"  # release left it untouched


# ---------------------------------------------------------------------------- post-F1: budgets


async def test_lock_waits_do_not_use_up_the_transient_retry_budget(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    """A delivery that waited several times behind a live holder still gets its full
    ``max_retries`` (3) for transient errors afterwards. Before the post-F1 change, every wait
    used up one transient retry, so this failed on the first transient error."""
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = f"nexus:tt:{a.tenant_id}:nexus.tenant.tests.leased_flaky:budget-1:lock"
    task_redis.set(lock, "token-of-a-live-worker", ex=LEASE)
    result = enqueue_tenant_task(
        leased_flaky, _principal(a), idempotency_key="budget-1", marker=marker, fail_times=3
    )
    hold_until = time.monotonic() + 3 * LEASE + 4  # long enough for at least three waits
    while time.monotonic() < hold_until:
        task_redis.expire(lock, LEASE)  # the live holder renews
        await asyncio.sleep(1)
    task_redis.delete(lock)
    outcome = await _await(result, wait=LEASE * 6)
    assert outcome["calls"] == 4  # three transient failures, then success
    assert outcome["attempt"] == 3  # the body sees transient attempts only, not lock waits


async def test_transient_retries_stay_bounded_after_lock_waits(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = f"nexus:tt:{a.tenant_id}:nexus.tenant.tests.leased_flaky:budget-2:lock"
    task_redis.set(lock, "token-of-a-dead-worker", ex=2)  # one short wait
    result = enqueue_tenant_task(
        leased_flaky, _principal(a), idempotency_key="budget-2", marker=marker, fail_times=99
    )
    with pytest.raises(TransientTaskError):
        await _await(result, wait=LEASE * 6)
    calls = int(task_redis.get(f"tests:leased_flaky:{marker}") or 0)  # type: ignore[arg-type]
    assert calls == 4  # the first try plus max_retries (3), however many lock waits came first


async def test_database_errors_after_lock_waits_are_retried_in_full(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = f"nexus:tt:{a.tenant_id}:nexus.tenant.tests.leased_flaky:budget-3:lock"
    task_redis.set(lock, "token-of-a-live-worker", ex=LEASE)
    result = enqueue_tenant_task(
        leased_flaky, _principal(a), idempotency_key="budget-3", marker=marker, fail_times=3,
        kind="database",
    )  # fmt: skip
    hold_until = time.monotonic() + 2 * LEASE + 3  # at least two waits
    while time.monotonic() < hold_until:
        task_redis.expire(lock, LEASE)
        await asyncio.sleep(1)
    task_redis.delete(lock)
    outcome = await _await(result, wait=LEASE * 6)
    assert outcome == {"calls": 4, "attempt": 3}


async def test_lock_waits_are_bounded_behind_a_holder_that_never_releases(
    celery_app: Celery, orgs: tuple[Org, Org], task_redis: redis.Redis
) -> None:
    """No infinite loop: behind a lock that is renewed forever, the delivery gives up after its
    wait budget (ceil(lock_ttl / lease) + 1 = 3 waits here) and never runs the body."""
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = f"nexus:tt:{a.tenant_id}:nexus.tenant.tests.leased_short:forever-1:lock"
    task_redis.set(lock, "token-of-a-stuck-holder", ex=LEASE)
    result = enqueue_tenant_task(leased_short, _principal(a), idempotency_key="forever-1",
                                 marker=marker)  # fmt: skip
    started = time.monotonic()
    while not result.ready() and time.monotonic() - started < 10 * LEASE:
        task_redis.expire(lock, LEASE)
        await asyncio.sleep(1)
    assert result.ready(), "the delivery kept waiting past its budget"
    # The worker fails it with LockBusy (logged); Celery hands the client the base class,
    # since it rebuilds remote exceptions from their message.
    with pytest.raises(TransientTaskError, match="another delivery of this task is running"):
        await _await(result, wait=5)
    assert task_redis.get(f"tests:leased_short:{marker}") is None  # the body never ran
    assert task_redis.get(lock) == b"token-of-a-stuck-holder"  # and the holder was untouched
    # It really waited: three retries, each about one lease apart while the holder renews.
    assert time.monotonic() - started >= 2 * LEASE


# ---------------------------------------------------------------------------- post-F1: frozen loop


def _frozen_delivery(redis_url: str, org: Org, key: str, marker: str, freeze: float) -> Any:
    """A delivery whose event loop is BLOCKED (synchronous sleep inside the body) for ``freeze``
    seconds: its lease renewal cannot run while the loop is frozen."""
    import redis.asyncio as aredis

    from nexus.tasks.tenancy import _run_once

    spec, ctx = _spec_and_ctx(org)

    async def frozen_body(client: Any) -> dict[str, Any]:
        await client.rpush(f"tests:frozen:{marker}:events", "A-start")
        time.sleep(freeze)  # noqa: ASYNC251 - the deliberate freeze under test
        await client.rpush(f"tests:frozen:{marker}:events", "A-end")
        return {"who": "A"}

    async def go() -> Any:
        client = aredis.Redis.from_url(f"{redis_url}/{TASK_REDIS_DB}")
        try:
            return await _run_once(spec, ctx, key, client, lambda: frozen_body(client),
                                   lease_seconds=LEASE)  # fmt: skip
        except Exception as exc:  # the outcome under test
            return exc
        finally:
            await client.aclose()

    return asyncio.run(go())


def _replacement_delivery(redis_url: str, org: Org, key: str, marker: str) -> Any:
    import redis.asyncio as aredis

    from nexus.tasks.tenancy import _run_once

    spec, ctx = _spec_and_ctx(org)

    async def body(client: Any) -> dict[str, Any]:
        await client.rpush(f"tests:frozen:{marker}:events", "B-start")
        await asyncio.sleep(1.0)
        await client.rpush(f"tests:frozen:{marker}:events", "B-end")
        return {"who": "B"}

    async def go() -> Any:
        client = aredis.Redis.from_url(f"{redis_url}/{TASK_REDIS_DB}")
        try:
            return await _run_once(spec, ctx, key, client, lambda: body(client),
                                   lease_seconds=LEASE)  # fmt: skip
        except Exception as exc:  # the outcome under test
            return exc
        finally:
            await client.aclose()

    return asyncio.run(go())


async def test_an_owner_frozen_past_its_lease_can_overlap_with_its_replacement(
    orgs: tuple[Org, Org], task_redis: redis.Redis, redis_url: str
) -> None:
    """KNOWN LIMITATION, measured (overnight audit, checkpoint 3). An owner whose event loop is
    blocked for longer than the lease cannot renew: the lock lapses, a replacement takes it and
    runs, and when the frozen owner wakes up with its body already finished nothing stops it.
    Both executed the body; the lock layer alone cannot prevent this. Database protections
    (test_overlap_protections) must cover the side effects."""
    a, _ = orgs
    marker = uuid.uuid4().hex
    lock = _leased_lock(a, "frozen-1")
    owner = asyncio.create_task(
        asyncio.to_thread(_frozen_delivery, redis_url, a, "frozen-1", marker, LEASE * 2.0)
    )
    await _until_locked(task_redis, lock)
    token_a = task_redis.get(lock)
    await asyncio.sleep(LEASE + 1.0)  # the frozen owner could not renew: its lease lapsed
    assert task_redis.get(lock) is None
    replacement = await asyncio.to_thread(_replacement_delivery, redis_url, a, "frozen-1", marker)
    frozen = await owner
    raw: list[Any] = task_redis.lrange(f"tests:frozen:{marker}:events", 0, -1)  # type: ignore[assignment]
    events = [e.decode() for e in raw]
    assert replacement == {"who": "B"}  # the replacement ran its whole body...
    assert events[:3] == ["A-start", "B-start", "B-end"]  # ...while A was still inside its own
    # When A's loop resumed, either its body finished first (A returns success), or the renewal
    # check ran first, found the token gone and fenced A (LeaseLost, body cancelled).
    from nexus.tasks.tenancy import LeaseLost

    assert frozen == {"who": "A"} or isinstance(frozen, LeaseLost), frozen
    print(  # noqa: T201 - evidence line for the overnight audit report
        "F3-FROZEN",
        "owner:",
        frozen if isinstance(frozen, dict) else type(frozen).__name__,
        "events:",
        events,
        "lock_after:",
        task_redis.get(lock) not in (None, token_a),
    )
