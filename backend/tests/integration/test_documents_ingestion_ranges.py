"""G3.5 C: large documents are indexed in checkpointed chunk ranges (migration 0016, ADR-0038).

Same real infrastructure as ``test_documents_ingestion`` (PostgreSQL with forced RLS, RabbitMQ,
Redis, SeaweedFS, Qdrant, an in-process ``solo`` worker consuming every work queue) and the
deterministic fake embedder, with ranges of 64 chunks so a ~200 KB document needs several ranges.
"""

from __future__ import annotations

import gc
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import asyncpg
import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from fastapi.testclient import TestClient

from nexus.core.async_runner import runner
from nexus.core.vectorstore import TenantVectorStore, VectorStoreError
from nexus.modules.documents.embeddings import FakeEmbedder
from nexus.tasks.app import create_celery_app, declare_dead_letter_topology
from nexus.tasks.documents import INDEX_RANGE_TASK, index_document_range
from nexus.tasks.tenancy import enqueue_tenant_task
from tests.integration.auth_support import Infra
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    qdrant_settings,
    s3_settings,
)
from tests.integration.mgmt_support import Org, new_org, org_client
from tests.integration.test_documents_ingestion import (
    _purge_ingest_queue,
    document,
    points,
    send,
    tenant_conn,
    upload,
    wait_for,
    wait_for_status,
)

WORKER_REDIS_DB = 7
RANGE = 64
LEASE = 10
WORDS = ["depot", "invoice", "forklift", "rota", "pallet", "audit", "supplier", "route", "badge"]


def corpus(chunks: int, seed: int = 0) -> str:
    """Plain business text of roughly ``chunks`` default-size chunks (no instruction-like text)."""
    lines: list[str] = []
    i = seed
    while sum(len(line) + 1 for line in lines) < chunks * 1050:
        a, b = WORDS[i % len(WORDS)], WORDS[(i * 7 + 3) % len(WORDS)]
        lines.append(
            f"Record {i}: the {a} team logged {i % 97} items for the {b} review in week {i % 52}."
        )
        i += 1
    return "\n".join(lines)


# ================================================================== fixtures


@pytest.fixture(scope="module")
def worker_app(
    rabbitmq_url: str, redis_url: str, migrated_postgres: PostgresInfo, s3: S3Info,
    qdrant: QdrantServer,
) -> Iterator[Celery]:  # fmt: skip
    settings = s3_settings(
        s3,
        database_url=migrated_postgres.app_url,
        redis_url=f"{redis_url}/{WORKER_REDIS_DB}",
        celery_broker_url=rabbitmq_url,
        celery_result_backend=f"{redis_url}/1",
        embedding_provider="fake",
        ingest_range_chunks=RANGE,
        task_lock_lease_seconds=LEASE,  # post-F1: crash-recovery test waits seconds, not a minute
        **qdrant_settings(qdrant, "admin"),
    )
    app = create_celery_app(settings)
    app.loader.import_default_modules()
    import celery.contrib.testing.tasks  # noqa: F401  (registers celery.ping for start_worker)

    declare_dead_letter_topology(app)
    _purge_ingest_queue(app)
    try:
        with start_worker(app, pool="solo", perform_ping_check=True, shutdown_timeout=30):
            yield app
            gc.collect()
    finally:
        _purge_ingest_queue(app)
        runner.close()


@pytest.fixture(autouse=True)
def _release_result_subscriptions() -> Iterator[None]:
    yield
    gc.collect()


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
def client(infra: Infra, qdrant: QdrantServer, worker_app: Celery) -> Iterator[TestClient]:
    with org_client(
        infra, raise_server_exceptions=False, **qdrant_settings(qdrant, "read_only")
    ) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "member", "viewer"))


class EmbedCounter:
    """Counts (and optionally slows) the fake embedder's work, in the in-process worker."""

    def __init__(self, delay: float = 0.0) -> None:
        self.texts = 0
        self.calls = 0
        self.delay = delay
        self._lock = threading.Lock()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original = FakeEmbedder.embed

        def embed(embedder: FakeEmbedder, texts: Any) -> list[list[float]]:
            with self._lock:
                self.calls += 1
                self.texts += len(texts)
            if self.delay:
                time.sleep(self.delay)
            return original(embedder, texts)

        monkeypatch.setattr(FakeEmbedder, "embed", embed)


async def progress(pg: PostgresInfo, tenant: uuid.UUID, document_id: str) -> dict[str, Any] | None:
    async with tenant_conn(pg, tenant) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM document_ingestion_progress WHERE document_id = $1",
            uuid.UUID(document_id),
        )
    return dict(row) if row else None


async def trust(pg: PostgresInfo, tenant: uuid.UUID, document_id: str) -> dict[str, Any] | None:
    async with tenant_conn(pg, tenant) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM document_trust WHERE document_id = $1", uuid.UUID(document_id)
        )
    return dict(row) if row else None


# ================================================================== tests


async def test_a_large_document_is_indexed_in_ranges(
    org: Org, migrated_postgres: PostgresInfo, qdrant: QdrantServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    counter = EmbedCounter()
    counter.install(monkeypatch)
    doc = upload(org, content=corpus(4 * RANGE + 10), name="large.md")
    body = wait_for_status(org, doc, "ready", timeout=120)
    total = body["ingestion"]["chunk_count"]
    assert total > 4 * RANGE
    # Every chunk embedded exactly once, every point stored once.
    assert counter.texts == total
    assert len(points(qdrant, org.tenant_id, doc)) == total
    row = await progress(migrated_postgres, org.tenant_id, doc)
    assert row is not None
    assert (row["total_chunks"], row["indexed_chunks"]) == (total, total)
    recorded = await trust(migrated_postgres, org.tenant_id, doc)
    assert recorded is not None
    # The screening result recorded with the checkpoint is what document_trust received.
    assert recorded["trust_level"] == row["trust_level"] == "clean"
    assert recorded["screening_version"] == row["screening_version"]
    assert recorded["screened_by"] == "ingestion"
    assert body["trust"]["level"] == "clean"


async def test_a_small_document_needs_no_progress_row(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    doc = upload(org, content=corpus(3), name="small.md")
    wait_for_status(org, doc, "ready")
    assert await progress(migrated_postgres, org.tenant_id, doc) is None


def test_a_small_upload_does_not_wait_for_a_whole_large_document(
    org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One embedding call per range (64 chunks), slowed so the large document takes >= 5 s.
    EmbedCounter(delay=0.5).install(monkeypatch)
    large = upload(org, content=corpus(10 * RANGE), name="large.md")
    wait_for(lambda: document(org, large)["ingestion"]["status"] == "processing", 30, "start")
    small = upload(org, content=corpus(2, seed=99), name="small.md")
    wait_for_status(org, small, "ready", timeout=60)
    # The small document finished while the large one was still being indexed.
    assert document(org, large)["ingestion"]["status"] == "processing"
    wait_for_status(org, large, "ready", timeout=120)


async def test_a_failed_range_resumes_at_its_checkpoint(
    org: Org, migrated_postgres: PostgresInfo, qdrant: QdrantServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    original = TenantVectorStore.upsert_chunks
    calls = {"n": 0}

    async def flaky(self: TenantVectorStore, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:  # the third range: a final (non-retryable) failure
            raise VectorStoreError("rejected")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(TenantVectorStore, "upsert_chunks", flaky)
    doc = upload(org, content=corpus(5 * RANGE), name="flaky.md")
    failed = wait_for_status(org, doc, "failed", timeout=120)
    assert failed["ingestion"]["error_code"] == "vector_store_rejected"
    row = await progress(migrated_postgres, org.tenant_id, doc)
    assert row is not None
    assert row["indexed_chunks"] == 2 * RANGE  # two ranges committed before the failure
    total = row["total_chunks"]

    monkeypatch.setattr(TenantVectorStore, "upsert_chunks", original)
    counter = EmbedCounter()
    counter.install(monkeypatch)
    resp = org.post(f"/v1/documents/{doc}/ingestion", "member")
    assert resp.status_code == 202, resp.text
    body = wait_for_status(org, doc, "ready", timeout=120)
    # Only the chunks after the checkpoint were embedded again.
    assert counter.texts == total - 2 * RANGE
    assert body["ingestion"]["chunk_count"] == total
    assert len(points(qdrant, org.tenant_id, doc)) == total
    done = await progress(migrated_postgres, org.tenant_id, doc)
    assert done is not None
    assert done["indexed_chunks"] == total


def test_stale_and_duplicate_range_messages_are_skipped(
    org: Org, worker_app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = EmbedCounter()
    counter.install(monkeypatch)
    doc = upload(org, content=corpus(2 * RANGE + 5), name="dupe.md")
    wait_for_status(org, doc, "ready", timeout=120)
    before = counter.texts
    for start in (0, RANGE, 2 * RANGE):
        result = send(worker_app, INDEX_RANGE_TASK, org.tenant_id, doc, start=start)
        assert result == {"status": "skipped", "reason": "ingestion_ready"}
    assert counter.texts == before  # nothing embedded again


def test_no_principal_may_enqueue_a_range() -> None:
    # Refused on the task's policy alone, before any principal or permission is looked at.
    principal: Any = object()
    with pytest.raises(PermissionError):
        enqueue_tenant_task(index_document_range, principal, document_id=str(uuid.uuid4()), start=0)


async def test_the_checkpoint_is_guarded_in_the_database(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    doc = upload(org, content=corpus(2 * RANGE + 5), name="guard.md")
    wait_for_status(org, doc, "ready", timeout=120)
    doc_id = uuid.UUID(doc)
    row = await progress(migrated_postgres, org.tenant_id, doc)
    assert row is not None
    refused = (asyncpg.InsufficientPrivilegeError, asyncpg.CheckViolationError)
    statements = [
        # backwards, past the end, the screening result, removal
        ("UPDATE document_ingestion_progress SET indexed_chunks = 0 WHERE document_id = $1",
         refused),
        ("UPDATE document_ingestion_progress SET indexed_chunks = indexed_chunks + 1 "
         "WHERE document_id = $1", refused),
        ("UPDATE document_ingestion_progress SET trust_level = 'flagged' WHERE document_id = $1",
         (asyncpg.InsufficientPrivilegeError,)),
        ("DELETE FROM document_ingestion_progress WHERE document_id = $1",
         (asyncpg.InsufficientPrivilegeError,)),
    ]  # fmt: skip
    for sql, errors in statements:
        with pytest.raises(errors):
            async with tenant_conn(migrated_postgres, org.tenant_id) as conn:
                await conn.execute(sql, doc_id)
    # Another tenant sees nothing.
    async with tenant_conn(migrated_postgres, uuid.uuid4()) as conn:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM document_ingestion_progress WHERE document_id = $1", doc_id
            )
            == 0
        )
    assert await progress(migrated_postgres, org.tenant_id, doc) == row


# ================================================================== screening step (follow-up)


async def test_a_large_document_is_screened_once_before_any_of_its_ranges(
    org: Org, migrated_postgres: PostgresInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nexus.modules.documents.ingestion as ingestion_module
    import nexus.modules.documents.screening as screening_module

    counter = EmbedCounter()
    counter.install(monkeypatch)
    screenings: list[tuple[int, int]] = []
    real = screening_module.screen_document  # what ingestion imported

    def recording(text: str, chunks: Any) -> Any:
        chunks = list(chunks)
        # (chunks screened, texts embedded so far)
        screenings.append((len(chunks), counter.texts))
        return real(text, chunks)

    monkeypatch.setattr(ingestion_module, "screen_document", recording)
    doc = upload(org, content=corpus(3 * RANGE + 5), name="large.md")
    body = wait_for_status(org, doc, "ready", timeout=120)
    total = body["ingestion"]["chunk_count"]

    large = [s for s in screenings if s[0] == total]
    assert len(large) == 1  # screened exactly once, whole document
    assert large[0][1] == 0  # ... before a single chunk of it was embedded
    assert counter.texts == total
    row = await progress(migrated_postgres, org.tenant_id, doc)
    assert row is not None
    assert (row["total_chunks"], row["indexed_chunks"]) == (total, total)
    assert body["trust"]["level"] == "clean"


def test_a_small_upload_overtakes_a_large_document_that_is_still_being_screened(
    org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nexus.modules.documents.ingestion as ingestion_module
    import nexus.modules.documents.screening as screening_module

    real = screening_module.screen_document  # what ingestion imported
    started = threading.Event()

    def slow(text: str, chunks: Any) -> Any:
        chunks = list(chunks)
        if len(chunks) > RANGE:  # only the large document's screening is slow
            started.set()
            time.sleep(4)
        return real(text, chunks)

    monkeypatch.setattr(ingestion_module, "screen_document", slow)
    EmbedCounter(delay=0.3).install(monkeypatch)
    large = upload(org, content=corpus(6 * RANGE), name="large.md")
    assert started.wait(30), "the large document's screening never started"
    # While the bulk queue is busy screening, a small upload arrives on the ingest queue. The
    # worker runs one task at a time: it takes the small upload next, before any range.
    small = upload(org, content=corpus(2, seed=7), name="small.md")
    wait_for_status(org, small, "ready", timeout=60)
    assert document(org, large)["ingestion"]["status"] == "processing"
    wait_for_status(org, large, "ready", timeout=120)


def test_no_principal_may_enqueue_the_screening_step(worker_app: Celery) -> None:
    from nexus.tasks.documents import SCREEN_LARGE_TASK, screen_large_document

    principal: Any = object()
    with pytest.raises(PermissionError):
        enqueue_tenant_task(screen_large_document, principal, document_id=str(uuid.uuid4()))
    # Screening and ranges share the bulk queue; the first (prepare) task stays on `ingest`.
    route = worker_app.amqp.router.route({}, SCREEN_LARGE_TASK)
    assert route["queue"].name == "ingest_bulk"


async def test_a_screening_message_for_a_small_or_finished_document_changes_nothing(
    org: Org, migrated_postgres: PostgresInfo, worker_app: Celery
) -> None:
    from nexus.tasks.documents import SCREEN_LARGE_TASK

    small = upload(org, content=corpus(3), name="small.md")
    wait_for_status(org, small, "ready")
    before = await trust(migrated_postgres, org.tenant_id, small)
    result = send(worker_app, SCREEN_LARGE_TASK, org.tenant_id, small)
    assert result == {"status": "skipped", "reason": "ingestion_ready"}
    assert await progress(migrated_postgres, org.tenant_id, small) is None
    assert await trust(migrated_postgres, org.tenant_id, small) == before


# ================================================================== post-F1: crash of a range task


async def test_a_crashed_range_task_is_recovered_by_its_redelivery(
    org: Org, worker_app: Celery, migrated_postgres: PostgresInfo, qdrant: QdrantServer,
    redis_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The worker running a document's third range dies (SIGKILL): its lock stays in Redis with
    the TTL the wrapper gave it, nobody renewing it, and RabbitMQ delivers the range message
    again. The document must still finish, without a person having to retry it."""
    import redis as sync_redis

    import nexus.tasks.documents as document_tasks
    from nexus.tasks.tenancy import tenant_task_spec

    real_continue = document_tasks._continue
    held: dict[str, Any] = {}
    paused = threading.Event()

    async def pause_before_third_range(ctx: Any, document_id: Any, result: dict[str, Any]) -> None:
        if result.get("next_start") == 2 * RANGE and not held:
            held.update(tenant=ctx.tenant_id, attempts=int(result.get("attempts") or 0))
            paused.set()  # the third range's message "was delivered" to the worker that dies
            return
        await real_continue(ctx, document_id, result)

    monkeypatch.setattr(document_tasks, "_continue", pause_before_third_range)
    doc = upload(org, content=corpus(5 * RANGE), name="crash.md")
    assert paused.wait(120), "the chain never reached the third range"
    before = await progress(migrated_postgres, org.tenant_id, doc)
    assert before is not None
    assert before["indexed_chunks"] == 2 * RANGE
    monkeypatch.setattr(document_tasks, "_continue", real_continue)

    key = f"{doc}:{2 * RANGE}:{held['attempts']}"
    spec = tenant_task_spec(INDEX_RANGE_TASK)
    assert spec is not None
    ttl = LEASE if getattr(spec, "leased", False) else spec.lock_ttl_seconds  # as the wrapper sets
    lock = f"nexus:tt:{org.tenant_id}:{INDEX_RANGE_TASK}:{key}:lock"
    client_ = sync_redis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
    try:
        client_.set(lock, "token-of-a-dead-worker", ex=ttl)
        worker_app.send_task(INDEX_RANGE_TASK, kwargs={
            "tenant_id": str(org.tenant_id), "document_id": doc, "start": 2 * RANGE,
            "idempotency_key": key,
        })  # fmt: skip
        body = wait_for_status(org, doc, "ready", timeout=120)
    finally:
        client_.close()
    done = await progress(migrated_postgres, org.tenant_id, doc)
    assert done is not None
    assert done["indexed_chunks"] == done["total_chunks"]
    assert body["ingestion"]["chunk_count"] == done["total_chunks"]
    assert len(points(qdrant, org.tenant_id, doc)) == done["total_chunks"]  # no duplicates


async def test_a_crashed_screening_task_is_recovered_by_its_redelivery(
    org: Org, worker_app: Celery, migrated_postgres: PostgresInfo, qdrant: QdrantServer,
    redis_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Same for the screening step of a large document (it runs before any range)."""
    import redis as sync_redis

    import nexus.tasks.documents as document_tasks
    from nexus.tasks.documents import SCREEN_LARGE_TASK
    from nexus.tasks.tenancy import tenant_task_spec

    real_continue = document_tasks._continue
    held: dict[str, Any] = {}
    paused = threading.Event()

    async def pause_before_screening(ctx: Any, document_id: Any, result: dict[str, Any]) -> None:
        if result.get("step") == "screen" and not held:
            held.update(attempts=int(result.get("attempts") or 0))
            paused.set()
            return
        await real_continue(ctx, document_id, result)

    monkeypatch.setattr(document_tasks, "_continue", pause_before_screening)
    doc = upload(org, content=corpus(3 * RANGE), name="crash-screen.md")
    assert paused.wait(120), "the chain never reached the screening step"
    assert await progress(migrated_postgres, org.tenant_id, doc) is None  # not screened yet
    monkeypatch.setattr(document_tasks, "_continue", real_continue)

    key = f"{doc}:screen:{held['attempts']}"
    spec = tenant_task_spec(SCREEN_LARGE_TASK)
    assert spec is not None
    ttl = LEASE if getattr(spec, "leased", False) else spec.lock_ttl_seconds
    lock = f"nexus:tt:{org.tenant_id}:{SCREEN_LARGE_TASK}:{key}:lock"
    client_ = sync_redis.Redis.from_url(f"{redis_url}/{WORKER_REDIS_DB}")
    try:
        client_.set(lock, "token-of-a-dead-worker", ex=ttl)
        worker_app.send_task(SCREEN_LARGE_TASK, kwargs={
            "tenant_id": str(org.tenant_id), "document_id": doc, "idempotency_key": key,
        })  # fmt: skip
        wait_for_status(org, doc, "ready", timeout=120)
    finally:
        client_.close()
    done = await progress(migrated_postgres, org.tenant_id, doc)
    assert done is not None
    assert done["indexed_chunks"] == done["total_chunks"]
    assert len(points(qdrant, org.tenant_id, doc)) == done["total_chunks"]
