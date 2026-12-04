"""G2.2: asynchronous document ingestion end to end.

Real PostgreSQL (``nexus_app``, forced RLS, migration 0014), RabbitMQ, Redis, the S3 adapter on
SeaweedFS, the pinned Qdrant image with its two keys, and an in-process worker (``solo`` pool)
holding the admin key. The API holds the read-only key and only publishes. Embeddings are the
deterministic fake: nothing is downloaded and no provider is called.
"""

from __future__ import annotations

import asyncio
import gc
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import asyncpg
import httpx
import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from fastapi.testclient import TestClient
from qdrant_client import models

from nexus.core.async_runner import runner
from nexus.core.config import QdrantAccess
from nexus.core.security.principal import Principal
from nexus.core.storage import S3ObjectStorage
from nexus.core.tenancy import TenantDatabase
from nexus.core.vectorstore import (
    PAYLOAD_KEYS,
    TenantVectorStore,
    VectorStoreUnavailableError,
    collection_name,
    create_qdrant_client,
)
from nexus.modules.documents.embeddings import FakeEmbedder
from nexus.modules.documents.ingestion import chunk_id
from nexus.modules.documents.repository import load_chunks
from nexus.modules.documents.retrieval import ChunkRetriever
from nexus.modules.documents.service import storage_key
from nexus.tasks.app import (
    WORK_QUEUES,
    build_work_queues,
    create_celery_app,
    declare_dead_letter_topology,
)
from nexus.tasks.documents import DEINDEX_TASK, INGEST_TASK, CeleryDocumentDispatcher
from tests.conftest import build_settings
from tests.integration.auth_support import Infra
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    qdrant_settings,
    s3_settings,
)
from tests.integration.gateway_support import app_connection, set_ctx
from tests.integration.mgmt_support import Org, new_org, org_client

WORKER_REDIS_DB = 5
EMBEDDER = FakeEmbedder()
COLLECTION = collection_name(EMBEDDER.model_id, EMBEDDER.dim)
SECTIONS = [
    "The launch moves to the ninth of March after the supplier review.",
    "Quarterly revenue grew in every region, led by the northern sales team.",
    "The security audit found two medium issues in the payment service.",
    "Hiring for the platform team pauses until the budget is approved.",
]
# About 4,000 characters: several chunks at the default size (1,200, overlap 150).
CONTENT = "\n\n".join(f"## Section {i}\n\n" + (s + " ") * 12 for i, s in enumerate(SECTIONS))


# ================================================================== fixtures


def _purge_ingest_queue(app: Celery) -> None:
    """Messages left by other test modules (uploads with no worker running) must not leak in."""
    with app.connection_for_write() as conn:
        channel = conn.default_channel
        for queue in build_work_queues():
            if queue.name in {"ingest", "ingest_bulk"}:
                bound = queue(channel)
                bound.declare()
                bound.purge()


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
        # G2.3: a worker embeds only when configured; these tests use the deterministic fake.
        embedding_provider="fake",
        # F1: short lease so crash-recovery tests (test_task_recovery) wait seconds, not minutes.
        task_lock_lease_seconds=10,
        **qdrant_settings(qdrant, "admin"),
    )
    app = create_celery_app(settings)
    app.loader.import_default_modules()
    import celery.contrib.testing.tasks  # noqa: F401  (registers celery.ping for start_worker)

    declare_dead_letter_topology(app)
    _purge_ingest_queue(app)
    try:
        # Milestone 4.1: like every production worker but the retention-worker, never the
        # retention queue (this worker has no purge credentials).
        queues = [q for q in WORK_QUEUES if q != "retention"]
        with start_worker(
            app, pool="solo", perform_ping_check=True, shutdown_timeout=30, queues=queues
        ):
            yield app
            gc.collect()
    finally:
        _purge_ingest_queue(app)
        runner.close()


@pytest.fixture(autouse=True)
def _release_result_subscriptions() -> Iterator[None]:
    yield
    gc.collect()  # see test_tenant_tasks._release_result_subscriptions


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
    # The API holds the read-only key and publishes to the same broker the worker consumes.
    with org_client(
        infra, raise_server_exceptions=False, **qdrant_settings(qdrant, "read_only")
    ) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "member", "viewer"))


@pytest.fixture
def other(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "viewer"))


@pytest.fixture
def no_auto_publish(client: TestClient) -> Iterator[None]:
    """Uploads do not publish; the test sends each message itself to control the order."""
    service = client.app.state.documents  # type: ignore[attr-defined]
    dispatcher, service.dispatcher = service.dispatcher, None
    yield
    service.dispatcher = dispatcher


@pytest.fixture
async def retriever(app_db: TenantDatabase, qdrant: QdrantServer) -> AsyncIterator[ChunkRetriever]:
    """Retrieval exactly as the API process would do it: read-only key, RLS-scoped database."""
    client = create_qdrant_client(build_settings(**qdrant_settings(qdrant, "read_only")))
    try:
        store = TenantVectorStore(client, access=QdrantAccess.READ_ONLY)
        yield ChunkRetriever(app_db, store, EMBEDDER)
    finally:
        await client.close()


# ================================================================== helpers


def upload(org: Org, who: str = "member", content: str = CONTENT, name: str = "plan.md") -> str:
    resp: httpx.Response = org.client.post(
        "/v1/documents",
        params={"filename": name},
        content=content.encode(),
        headers={**org._h(who), "Content-Type": "text/markdown"},
    )
    assert resp.status_code == 201, resp.text
    document_id: str = resp.json()["id"]
    return document_id


def document(org: Org, document_id: str, who: str = "viewer") -> dict[str, Any]:
    resp = org.get(f"/v1/documents/{document_id}", who)
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def wait_for(predicate: Callable[[], Any], timeout: float = 60, what: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.2)


def wait_for_status(org: Org, document_id: str, status: str, timeout: float = 60) -> dict[str, Any]:
    def current() -> dict[str, Any] | None:
        body = document(org, document_id)
        return body if body["ingestion"]["status"] == status else None

    result: dict[str, Any] = wait_for(current, timeout, f"ingestion status {status}")
    return result


def send(app: Celery, task: str, tenant: uuid.UUID, document_id: str, **extra: Any) -> Any:
    """Publish a raw message (bypassing the API) and wait for its result."""
    result = app.send_task(
        task, kwargs={"tenant_id": str(tenant), "document_id": document_id, **extra}
    )
    return result.get(timeout=90)


def points(server: QdrantServer, tenant: uuid.UUID, document_id: str) -> list[Any]:
    client = server.client(server.admin_key)
    try:
        if not client.collection_exists(COLLECTION):
            return []
        found, _ = client.scroll(
            COLLECTION,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="tenant_id", match=models.MatchValue(value=str(tenant))
                    ),
                    models.FieldCondition(
                        key="document_id", match=models.MatchValue(value=document_id)
                    ),
                ]
            ),
            limit=10_000,
            with_payload=True,
            with_vectors=False,
        )
        return list(found)
    finally:
        client.close()


@asynccontextmanager
async def tenant_conn(pg: PostgresInfo, tenant: uuid.UUID) -> AsyncIterator[asyncpg.Connection]:
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, tenant)
        yield conn


async def chunks(pg: PostgresInfo, tenant: uuid.UUID, document_id: str) -> list[dict[str, Any]]:
    async with tenant_conn(pg, tenant) as conn:
        rows = await conn.fetch(
            "SELECT * FROM document_chunks WHERE document_id = $1 ORDER BY chunk_index",
            uuid.UUID(document_id),
        )
    return [dict(r) for r in rows]


async def ingestion(pg: PostgresInfo, tenant: uuid.UUID, document_id: str) -> dict[str, Any] | None:
    async with tenant_conn(pg, tenant) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM document_ingestions WHERE document_id = $1", uuid.UUID(document_id)
        )
    return dict(row) if row else None


def principal(org: Org, who: str = "member") -> Principal:
    account = org[who]
    return Principal.for_user_session(
        tenant_id=org.tenant_id, user_id=account.user_id, membership_id=account.membership_id,
        session_id=uuid.uuid4(), role=who, role_rank=40, role_permissions={"documents:read"},
    )  # fmt: skip


@contextmanager
def pg_error(match: str) -> Iterator[None]:
    with pytest.raises(asyncpg.PostgresError, match=match):
        yield


@contextmanager
def failing_upserts(monkeypatch: pytest.MonkeyPatch, times: int | None) -> Iterator[list[int]]:
    """Make the worker's vector writes fail ``times`` times (None: always) with an outage."""
    original = TenantVectorStore.upsert_chunks
    calls: list[int] = []

    async def flaky(self: TenantVectorStore, *args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if times is None or len(calls) <= times:
            raise VectorStoreUnavailableError("simulated outage")
        await original(self, *args, **kwargs)

    monkeypatch.setattr(TenantVectorStore, "upsert_chunks", flaky)
    yield calls
    monkeypatch.setattr(TenantVectorStore, "upsert_chunks", original)


# ================================================================== the happy path


async def test_upload_is_ingested_asynchronously(
    org: Org, qdrant: QdrantServer, migrated_postgres: PostgresInfo
) -> None:
    document_id = upload(org)
    pending = document(org, document_id)["ingestion"]
    assert pending["status"] in {"pending", "processing", "ready"}

    ready = wait_for_status(org, document_id, "ready")["ingestion"]
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    assert ready["chunk_count"] == len(stored) > 1
    assert ready["attempts"] == 1
    assert ready["error_code"] is None

    # Chunks are exact slices of the document, in order, with deterministic ids.
    for i, row in enumerate(stored):
        assert row["chunk_index"] == i
        assert row["id"] == chunk_id(uuid.UUID(document_id), i)
        assert row["content"] == CONTENT[row["char_start"] : row["char_end"]]
        assert row["tenant_id"] == org.tenant_id

    # One point per chunk, id = chunk id, payload = identifiers only (no text).
    found = points(qdrant, org.tenant_id, document_id)
    assert sorted(str(p.id) for p in found) == sorted(str(r["id"]) for r in stored)
    for point in found:
        assert set(point.payload) == PAYLOAD_KEYS
        assert point.payload["tenant_id"] == str(org.tenant_id)
        assert point.payload["embedding_model"] == EMBEDDER.model_id
        assert not any(section[:20] in str(point.payload) for section in SECTIONS)

    state = await ingestion(migrated_postgres, org.tenant_id, document_id)
    assert state is not None
    assert (state["chunk_size"], state["chunk_overlap"]) == (1200, 150)
    assert (state["embedding_model"], state["embedding_dim"]) == (EMBEDDER.model_id, EMBEDDER.dim)
    assert state["started_at"] is not None
    assert state["finished_at"] is not None


async def test_retrieval_is_tenant_scoped_and_reads_text_from_postgres(
    org: Org, other: Org, retriever: ChunkRetriever, migrated_postgres: PostgresInfo
) -> None:
    mine = upload(org)
    theirs = upload(other, "owner")  # identical content in another workspace
    wait_for_status(org, mine, "ready")
    wait_for_status(other, theirs, "ready")

    results = await retriever.retrieve(
        principal(org), "when does the launch move to March", limit=5
    )
    assert results
    assert {r.document_id for r in results} == {uuid.UUID(mine)}
    assert "launch moves to the ninth of March" in results[0].content
    assert results[0].filename == "plan.md"
    for r in results:
        assert r.content == CONTENT[r.char_start : r.char_end]

    their_results = await retriever.retrieve(
        principal(other, "owner"), "when does the launch move to March", limit=5
    )
    assert {r.document_id for r in their_results} == {uuid.UUID(theirs)}
    mine_ids = {r.chunk_id for r in results}
    assert mine_ids.isdisjoint({r.chunk_id for r in their_results})


class _OtherModel(FakeEmbedder):
    model_id = "fake-hash-v2"  # same vectors, another identity: must never see v1's vectors


class _OtherSize(FakeEmbedder):
    dim = 32


async def test_vectors_of_another_model_or_size_are_never_returned(
    org: Org, qdrant: QdrantServer, app_db: TenantDatabase
) -> None:
    """G2.3: model identity and size select the collection and the chunk rows; nothing mixes."""
    mine = upload(org)
    wait_for_status(org, mine, "ready")
    client = create_qdrant_client(build_settings(**qdrant_settings(qdrant, "read_only")))
    try:
        store = TenantVectorStore(client, access=QdrantAccess.READ_ONLY)
        query = "when does the launch move to March"
        assert await ChunkRetriever(app_db, store, EMBEDDER).retrieve(principal(org), query)
        for other in (_OtherModel(), _OtherSize()):
            assert await ChunkRetriever(app_db, store, other).retrieve(principal(org), query) == []
    finally:
        await client.close()
    # Even with the right chunk ids, PostgreSQL returns text only for the recorded model and size.
    ids = [chunk_id(uuid.UUID(mine), i) for i in range(3)]
    async with app_db.scoped(principal(org).tenant_context()) as session:
        assert (
            len(
                await load_chunks(
                    session, ids, embedding_model=EMBEDDER.model_id, embedding_dim=EMBEDDER.dim
                )
            )
            == 3
        )
        assert (
            await load_chunks(session, ids, embedding_model=EMBEDDER.model_id, embedding_dim=384)
            == {}
        )
        assert await load_chunks(session, ids, embedding_model="fake-hash-v2",
                                 embedding_dim=EMBEDDER.dim) == {}  # fmt: skip


async def test_the_api_key_for_queries_cannot_write_vectors(qdrant: QdrantServer) -> None:
    raw = qdrant.client(qdrant.read_only_key)
    try:
        with pytest.raises(Exception, match=r"403|Forbidden|forbidden"):
            raw.upsert(
                COLLECTION,
                points=[models.PointStruct(id=str(uuid.uuid4()), vector=[0.1] * EMBEDDER.dim,
                                           payload={"tenant_id": "x"})],
            )  # fmt: skip
    finally:
        raw.close()


# ================================================================== duplicates and retries


async def test_duplicate_jobs_do_not_duplicate_chunks_or_points(
    org: Org, worker_app: Celery, qdrant: QdrantServer, migrated_postgres: PostgresInfo,
    no_auto_publish: None,
) -> None:  # fmt: skip
    document_id = upload(org)
    # Three copies of the same job, published back to back before the first one runs.
    results = [
        worker_app.send_task(
            INGEST_TASK, kwargs={"tenant_id": str(org.tenant_id), "document_id": document_id}
        )
        for _ in range(3)
    ]
    outcomes = [r.get(timeout=90) for r in results]
    assert [o["status"] for o in outcomes] == ["ready", "ready", "ready"]
    assert sum(1 for o in outcomes if o.get("skipped")) == 2
    first = await chunks(migrated_postgres, org.tenant_id, document_id)
    assert len(points(qdrant, org.tenant_id, document_id)) == len(first)

    # And again after it is ready: nothing changes, attempts stay at 1.
    again = send(worker_app, INGEST_TASK, org.tenant_id, document_id)
    assert again == {"status": "ready", "skipped": True}
    assert await chunks(migrated_postgres, org.tenant_id, document_id) == first
    assert len(points(qdrant, org.tenant_id, document_id)) == len(first)
    row = await ingestion(migrated_postgres, org.tenant_id, document_id)
    assert row is not None
    assert row["attempts"] == 1


async def test_a_vector_store_outage_is_retried_then_succeeds(
    org: Org, worker_app: Celery, qdrant: QdrantServer, migrated_postgres: PostgresInfo,
    monkeypatch: pytest.MonkeyPatch, no_auto_publish: None,
) -> None:  # fmt: skip
    document_id = upload(org)
    with failing_upserts(monkeypatch, times=2) as calls:
        outcome = send(worker_app, INGEST_TASK, org.tenant_id, document_id)
    assert outcome["status"] == "ready"
    assert outcome["attempts"] == 3  # two failed attempts, then success
    assert len(calls) >= 3
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    assert len(points(qdrant, org.tenant_id, document_id)) == len(stored)
    body = document(org, document_id)["ingestion"]
    assert (body["status"], body["attempts"], body["chunk_count"]) == ("ready", 3, len(stored))


async def test_exhausted_retries_record_the_failure_and_can_be_requested_again(
    org: Org, worker_app: Celery, qdrant: QdrantServer, migrated_postgres: PostgresInfo,
    monkeypatch: pytest.MonkeyPatch, no_auto_publish: None,
) -> None:  # fmt: skip
    document_id = upload(org)
    with failing_upserts(monkeypatch, times=None):
        outcome = send(worker_app, INGEST_TASK, org.tenant_id, document_id)
    assert outcome == {"status": "failed", "error_code": "vector_store_unavailable"}
    failed = document(org, document_id)["ingestion"]
    assert (failed["status"], failed["error_code"], failed["attempts"]) == (
        "failed", "vector_store_unavailable", 4,
    )  # fmt: skip
    assert points(qdrant, org.tenant_id, document_id) == []
    # A redelivered copy of the failed job does not run again.
    assert send(worker_app, INGEST_TASK, org.tenant_id, document_id) == {
        "status": "failed",
        "skipped": True,
    }

    # The outage is over: the member requests the ingestion again.
    resp = org.post(f"/v1/documents/{document_id}/ingestion", "member")
    assert resp.status_code == 202, resp.text
    assert resp.json()["ingestion"]["status"] == "pending"
    assert resp.json()["ingestion"]["error_code"] is None
    outcome = send(worker_app, INGEST_TASK, org.tenant_id, document_id)
    assert outcome["status"] == "ready"
    ready = document(org, document_id)["ingestion"]
    assert (ready["status"], ready["attempts"]) == ("ready", 5)
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    assert len(points(qdrant, org.tenant_id, document_id)) == len(stored)


def test_requesting_ingestion_again_is_refused_when_not_retryable(org: Org) -> None:
    document_id = upload(org)
    wait_for_status(org, document_id, "ready")
    resp = org.post(f"/v1/documents/{document_id}/ingestion", "member")
    assert (resp.status_code, resp.json()["code"]) == (409, "ingestion_not_retryable")
    assert org.post(f"/v1/documents/{document_id}/ingestion", "viewer").status_code == 403
    assert org.post(f"/v1/documents/{uuid.uuid4()}/ingestion", "member").status_code == 404


async def test_the_retry_endpoint_publishes_a_pending_ingestion(
    org: Org, client: TestClient, no_auto_publish: None
) -> None:
    """A lost publish (the broker was down at upload) is recovered by requesting it again."""
    document_id = upload(org)
    await asyncio.sleep(1)
    assert document(org, document_id)["ingestion"]["status"] == "pending"  # nothing was published
    service = client.app.state.documents  # type: ignore[attr-defined]
    service.dispatcher = CeleryDocumentDispatcher(client.app.state.task_publisher)  # type: ignore[attr-defined]
    resp = org.post(f"/v1/documents/{document_id}/ingestion", "member")
    assert resp.status_code == 202
    wait_for_status(org, document_id, "ready")


# ================================================================== failures


async def test_a_missing_object_fails_without_retrying(
    org: Org, infra: Infra, worker_app: Celery, qdrant: QdrantServer,
    migrated_postgres: PostgresInfo, no_auto_publish: None,
) -> None:  # fmt: skip
    document_id = upload(org)
    async with S3ObjectStorage.from_settings(infra.settings()) as storage:
        await storage.delete(storage_key(org.tenant_id, uuid.UUID(document_id)))
    outcome = send(worker_app, INGEST_TASK, org.tenant_id, document_id)
    assert outcome == {"status": "failed", "error_code": "object_missing"}
    body = document(org, document_id)["ingestion"]
    assert (body["status"], body["error_code"], body["attempts"]) == ("failed", "object_missing", 1)
    assert await chunks(migrated_postgres, org.tenant_id, document_id) == []
    assert points(qdrant, org.tenant_id, document_id) == []


async def test_changed_content_is_refused(
    org: Org, infra: Infra, worker_app: Celery, no_auto_publish: None
) -> None:
    document_id = upload(org)
    async with S3ObjectStorage.from_settings(infra.settings()) as storage:
        key = storage_key(org.tenant_id, uuid.UUID(document_id))
        await storage.put(key, b"replaced behind the database's back", content_type="text/plain")
    outcome = send(worker_app, INGEST_TASK, org.tenant_id, document_id)
    assert outcome == {"status": "failed", "error_code": "content_mismatch"}


# ================================================================== deletion


async def test_deleting_a_ready_document_removes_its_vectors(
    org: Org, qdrant: QdrantServer, retriever: ChunkRetriever, migrated_postgres: PostgresInfo
) -> None:
    document_id = upload(org)
    wait_for_status(org, document_id, "ready")
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    assert len(points(qdrant, org.tenant_id, document_id)) == len(stored)

    assert org.delete(f"/v1/documents/{document_id}", "member").status_code == 204
    wait_for(lambda: not points(qdrant, org.tenant_id, document_id), what="vectors removed")
    # Chunk rows are append-only and stay; retrieval no longer returns the document.
    assert len(await chunks(migrated_postgres, org.tenant_id, document_id)) == len(stored)
    assert await retriever.retrieve(principal(org), "launch moves to March") == []
    row = await ingestion(migrated_postgres, org.tenant_id, document_id)
    assert row is not None
    assert row["status"] == "ready"


async def test_deleting_before_processing_cancels_the_ingestion(
    org: Org, worker_app: Celery, qdrant: QdrantServer, migrated_postgres: PostgresInfo,
    no_auto_publish: None,
) -> None:  # fmt: skip
    document_id = upload(org)
    assert org.delete(f"/v1/documents/{document_id}", "member").status_code == 204
    assert send(worker_app, INGEST_TASK, org.tenant_id, document_id) == {"status": "cancelled"}
    row = await ingestion(migrated_postgres, org.tenant_id, document_id)
    assert row is not None
    assert row["status"] == "cancelled"
    assert await chunks(migrated_postgres, org.tenant_id, document_id) == []
    assert points(qdrant, org.tenant_id, document_id) == []


async def test_retrieval_ignores_a_deleted_document_even_before_deindexing(
    org: Org, client: TestClient, qdrant: QdrantServer, retriever: ChunkRetriever
) -> None:
    document_id = upload(org)
    wait_for_status(org, document_id, "ready")
    service = client.app.state.documents  # type: ignore[attr-defined]
    service.dispatcher = None  # the de-index task is never published
    assert org.delete(f"/v1/documents/{document_id}", "member").status_code == 204
    assert points(qdrant, org.tenant_id, document_id)  # vectors still there...
    assert await retriever.retrieve(principal(org), "launch moves to March") == []  # ...unused


async def test_a_live_document_is_never_deindexed(
    org: Org, worker_app: Celery, qdrant: QdrantServer
) -> None:
    document_id = upload(org)
    wait_for_status(org, document_id, "ready")
    before = len(points(qdrant, org.tenant_id, document_id))
    outcome = send(worker_app, DEINDEX_TASK, org.tenant_id, document_id)
    assert outcome == {"status": "live", "skipped": True}
    assert len(points(qdrant, org.tenant_id, document_id)) == before > 0


# ================================================================== tenant isolation


async def test_a_forged_message_cannot_ingest_or_deindex_another_tenants_document(
    org: Org, other: Org, worker_app: Celery, qdrant: QdrantServer,
    migrated_postgres: PostgresInfo, no_auto_publish: None,
) -> None:  # fmt: skip
    theirs = upload(other, "owner")
    # The message claims the attacker's tenant but names the victim's document.
    assert send(worker_app, INGEST_TASK, org.tenant_id, theirs) == {"status": "not_found"}
    assert send(worker_app, DEINDEX_TASK, org.tenant_id, theirs) == {"status": "not_found"}
    row = await ingestion(migrated_postgres, other.tenant_id, theirs)
    assert row is not None
    assert (row["status"], row["attempts"]) == ("pending", 0)
    assert await chunks(migrated_postgres, other.tenant_id, theirs) == []
    assert points(qdrant, org.tenant_id, theirs) == []
    assert points(qdrant, other.tenant_id, theirs) == []


@pytest.mark.parametrize("bad", ["not-a-uuid", "", str(uuid.uuid4()).upper()])
def test_malformed_document_ids_are_rejected(org: Org, worker_app: Celery, bad: str) -> None:
    result = worker_app.send_task(
        INGEST_TASK, kwargs={"tenant_id": str(org.tenant_id), "document_id": bad}
    )
    with pytest.raises(Exception, match="invalid_document_id"):
        result.get(timeout=30)


async def test_row_level_security_isolates_chunks_and_ingestions(
    org: Org, other: Org, migrated_postgres: PostgresInfo
) -> None:
    mine, theirs = upload(org), upload(other, "owner")
    wait_for_status(org, mine, "ready")
    wait_for_status(other, theirs, "ready")
    pg = migrated_postgres
    async with tenant_conn(pg, org.tenant_id) as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM document_chunks WHERE document_id = $1", uuid.UUID(theirs)
        ) == 0  # fmt: skip
        assert await conn.fetchval(
            "SELECT count(*) FROM document_ingestions WHERE document_id = $1", uuid.UUID(theirs)
        ) == 0  # fmt: skip
        assert await conn.execute(
            "UPDATE document_ingestions SET status = 'pending' WHERE document_id = $1",
            uuid.UUID(theirs),
        ) == "UPDATE 0"  # fmt: skip
    # Writing a chunk for the other tenant is refused by the policy.
    async with app_connection(pg) as conn:
        with pg_error("row-level security"):
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id)
                await conn.execute(
                    "INSERT INTO document_chunks (id, tenant_id, document_id, chunk_index, "
                    "char_start, char_end, content, content_sha256) VALUES "
                    "($1, $2, $3, 99, 0, 1, 'x', repeat('a', 64))",
                    uuid.uuid4(), other.tenant_id, uuid.UUID(theirs),
                )  # fmt: skip


async def test_database_rules_for_chunks_and_ingestion_states(
    org: Org, worker_app: Celery, migrated_postgres: PostgresInfo, no_auto_publish: None
) -> None:
    document_id = uuid.UUID(upload(org))
    assert send(worker_app, INGEST_TASK, org.tenant_id, str(document_id))["status"] == "ready"
    pg = migrated_postgres

    async def refused(statement: str, *args: Any, match: str) -> None:
        async with app_connection(pg) as conn:
            with pg_error(match):
                async with conn.transaction():
                    await set_ctx(conn, org.tenant_id)
                    await conn.execute(statement, *args)

    # Chunks are append-only for the runtime role.
    await refused("UPDATE document_chunks SET content = 'x'", match="permission denied")
    await refused("DELETE FROM document_chunks", match="permission denied")
    await refused("TRUNCATE document_chunks", match="permission denied")
    # A ready ingestion is final; parameters can't change; no row starts beyond pending.
    await refused(
        "UPDATE document_ingestions SET status = 'processing' WHERE document_id = $1",
        document_id, match="ingestion is final",
    )  # fmt: skip
    await refused("DELETE FROM document_ingestions", match="permission denied")
    other_document = uuid.UUID(upload(org, name="second.md"))
    await refused(
        "UPDATE document_ingestions SET status = 'ready' WHERE document_id = $1",
        other_document, match="invalid ingestion transition pending -> ready",
    )  # fmt: skip
