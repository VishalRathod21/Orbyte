"""G2.2 units: chunking, the fake embedder, the vector store wrapper and task wiring (no I/O)."""

from __future__ import annotations

import math
import uuid
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest

from nexus.core.config import QdrantAccess
from nexus.core.security.authorization import AuthorizationDenied
from nexus.core.security.principal import Principal
from nexus.core.vectorstore import (
    COLLECTION_PREFIX,
    PAYLOAD_KEYS,
    ChunkVector,
    TenantVectorStore,
    VectorStoreAccessError,
    VectorStoreError,
    collection_name,
)
from nexus.modules.documents.chunking import (
    MAX_CHUNK_SIZE,
    MIN_CHUNK_SIZE,
    chunk_text,
    normalize,
)
from nexus.modules.documents.embeddings import FakeEmbedder
from nexus.modules.documents.ingestion import chunk_id
from nexus.tasks.app import create_celery_app
from nexus.tasks.documents import DEINDEX_TASK, INGEST_TASK, REINDEX_TASK, _document_id
from nexus.tasks.tenancy import TenantTaskRejected, enqueue_tenant_task, tenant_task_spec
from tests.conftest import build_settings

PARAGRAPHS = "\n\n".join(
    f"Paragraph {i}. " + " ".join(f"word{i}_{j}" for j in range(40)) for i in range(30)
)


# ================================================================== chunking


def test_normalize_removes_bom_and_unifies_line_endings() -> None:
    assert normalize("﻿a\r\nb\rc\nd") == "a\nb\nc\nd"
    assert normalize("no bom") == "no bom"


@pytest.mark.parametrize(("size", "overlap"), [(200, 0), (500, 100), (1200, 150), (800, 400)])
def test_chunks_are_exact_slices_within_the_size(size: int, overlap: int) -> None:
    chunks = chunk_text(PARAGRAPHS, size=size, overlap=overlap)
    assert len(chunks) > 1
    for i, chunk in enumerate(chunks):
        assert chunk.index == i
        assert chunk.text == PARAGRAPHS[chunk.start : chunk.end]  # citations rely on this
        assert 0 < len(chunk.text) <= size
        assert chunk.text == chunk.text.strip()
    # Ordered, and every character of the text belongs to some chunk (no gaps beyond whitespace).
    covered: set[int] = set()
    for chunk in chunks:
        covered.update(range(chunk.start, chunk.end))
    missing = [
        i for i in range(len(PARAGRAPHS)) if i not in covered and not PARAGRAPHS[i].isspace()
    ]
    assert missing == []
    assert [c.start for c in chunks] == sorted(c.start for c in chunks)


def test_chunking_is_deterministic() -> None:
    first = chunk_text(PARAGRAPHS, size=600, overlap=100)
    assert first == chunk_text(PARAGRAPHS, size=600, overlap=100)
    assert first != chunk_text(PARAGRAPHS, size=600, overlap=50)


def test_overlap_repeats_text_between_neighbours() -> None:
    chunks = chunk_text(PARAGRAPHS, size=500, overlap=120)
    overlaps = [b.start < a.end for a, b in pairwise(chunks)]
    assert any(overlaps)
    no_overlap = chunk_text(PARAGRAPHS, size=500, overlap=0)
    assert all(b.start >= a.end for a, b in pairwise(no_overlap))


def test_breaks_prefer_paragraphs_then_sentences() -> None:
    text = "First sentence here. " * 30 + "\n\n" + "Second block text. " * 30
    chunks = chunk_text(text, size=700, overlap=0)
    assert chunks[0].text.endswith(".")  # ended at a sentence or paragraph, not mid-word
    assert all(not c.text[-1].isalnum() or c.end == len(text) for c in chunks)


def test_a_long_unbroken_word_is_cut_at_the_size() -> None:
    text = "x" * 1000
    chunks = chunk_text(text, size=300, overlap=0)
    assert [len(c.text) for c in chunks] == [300, 300, 300, 100]


def test_small_unicode_and_whitespace_inputs() -> None:
    assert chunk_text("", size=200, overlap=0) == []
    assert chunk_text("   \n\n\t ", size=200, overlap=0) == []
    (only,) = chunk_text("  नमस्ते दुनिया  ", size=200, overlap=0)
    assert only.text == "नमस्ते दुनिया"
    assert (only.start, only.end) == (2, 15)


@pytest.mark.parametrize(
    ("size", "overlap"),
    [(MIN_CHUNK_SIZE - 1, 0), (MAX_CHUNK_SIZE + 1, 0), (400, 201), (400, -1)],
)
def test_invalid_parameters(size: int, overlap: int) -> None:
    with pytest.raises(ValueError, match="chunk"):
        chunk_text("text", size=size, overlap=overlap)


def test_chunk_ids_are_deterministic_per_document_and_position() -> None:
    document = uuid.uuid4()
    assert chunk_id(document, 0) == chunk_id(document, 0)
    assert chunk_id(document, 0) != chunk_id(document, 1)
    assert chunk_id(document, 0) != chunk_id(uuid.uuid4(), 0)


# ================================================================== fake embedder


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_fake_embeddings_are_deterministic_unit_vectors() -> None:
    embedder = FakeEmbedder()
    texts = ["the launch moves to March", "", "!!!", "नमस्ते दुनिया"]
    first = embedder.embed(texts)
    assert first == FakeEmbedder().embed(texts)
    for vector in first:
        assert len(vector) == embedder.dim == 64
        assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-9)


def test_shared_words_score_higher_than_unrelated_text() -> None:
    query, related, unrelated = FakeEmbedder().embed(
        ["when does the launch move", "The launch moves to the ninth of March.",
         "Quarterly revenue grew in every region."]
    )  # fmt: skip
    assert _cosine(query, related) > _cosine(query, unrelated)


# ================================================================== vector store wrapper


class StubClient:
    """Records every call the wrapper makes; answers like an empty, healthy Qdrant."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.existing: set[str] = set()
        self.points: list[Any] = []

    async def collection_exists(self, name: str) -> bool:
        self.calls.append(("collection_exists", {"name": name}))
        return name in self.existing

    async def create_collection(self, **kw: Any) -> None:
        self.calls.append(("create_collection", kw))
        self.existing.add(kw["collection_name"])

    async def get_collection(self, name: str) -> Any:
        from qdrant_client import models  # test-only: the wrapper's own types

        self.calls.append(("get_collection", {"name": name}))
        params = models.VectorParams(size=64, distance=models.Distance.COSINE)
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=params)))

    async def create_payload_index(self, **kw: Any) -> None:
        self.calls.append(("create_payload_index", kw))

    async def upsert(self, **kw: Any) -> None:
        self.calls.append(("upsert", kw))

    async def get_collections(self) -> Any:
        self.calls.append(("get_collections", {}))
        return SimpleNamespace(
            collections=[SimpleNamespace(name=n) for n in [*self.existing, "unrelated"]]
        )

    async def delete(self, **kw: Any) -> None:
        self.calls.append(("delete", kw))

    async def count(self, **kw: Any) -> Any:
        self.calls.append(("count", kw))
        return SimpleNamespace(count=0)

    async def query_points(self, **kw: Any) -> Any:
        self.calls.append(("query_points", kw))
        return SimpleNamespace(points=self.points)


def _tenant_values(flt: Any) -> list[str]:
    return [c.match.value for c in flt.must if c.key == "tenant_id"]


def _store(access: QdrantAccess = QdrantAccess.ADMIN) -> tuple[TenantVectorStore, StubClient]:
    client = StubClient()
    return TenantVectorStore(client, access=access), client  # type: ignore[arg-type]


def test_collection_names_include_model_and_size() -> None:
    assert collection_name("fake-hash-v1", 64) == "nexus_chunks__fake_hash_v1__d64"
    assert collection_name("BAAI/bge-small-en-v1.5", 384).startswith(COLLECTION_PREFIX)
    assert collection_name("fake-hash-v1", 64) != collection_name("fake-hash-v1", 384)
    for model, dim in (("", 64), ("///", 64), ("ok", 0), ("ok", 9000), ("x" * 101, 64)):
        with pytest.raises(ValueError, match="invalid embedding model"):
            collection_name(model, dim)


async def test_read_only_store_refuses_every_change_before_any_request() -> None:
    store, client = _store(QdrantAccess.READ_ONLY)
    tenant, document = uuid.uuid4(), uuid.uuid4()
    assert store.writable is False
    with pytest.raises(VectorStoreAccessError):
        await store.ensure_collection("fake-hash-v1", 64)
    with pytest.raises(VectorStoreAccessError):
        await store.upsert_chunks(tenant, embedding_model="fake-hash-v1", dim=64, chunks=[])
    with pytest.raises(VectorStoreAccessError):
        await store.delete_document(tenant, document)
    assert client.calls == []


async def test_upsert_payload_holds_identifiers_only_and_is_tenant_scoped() -> None:
    store, client = _store()
    tenant, document = uuid.uuid4(), uuid.uuid4()
    chunks = [ChunkVector(chunk_id(document, i), document, i, [0.125] * 64) for i in range(3)]
    await store.upsert_chunks(tenant, embedding_model="fake-hash-v1", dim=64, chunks=chunks)
    created = [kw for name, kw in client.calls if name == "create_collection"]
    assert created[0]["vectors_config"].size == 64
    indexes = {
        kw["field_name"]: kw["field_schema"]
        for n, kw in client.calls
        if n == "create_payload_index"
    }
    assert indexes["tenant_id"].is_tenant is True
    (upsert,) = [kw for name, kw in client.calls if name == "upsert"]
    for point, chunk in zip(upsert["points"], chunks, strict=True):
        assert point.id == str(chunk.chunk_id)
        assert set(point.payload) == PAYLOAD_KEYS  # no text, ever
        assert point.payload["tenant_id"] == str(tenant)
        assert point.payload["document_id"] == str(document)
    assert upsert["wait"] is True


async def test_wrong_vector_size_is_refused() -> None:
    store, _ = _store()
    bad = [ChunkVector(uuid.uuid4(), uuid.uuid4(), 0, [0.1] * 10)]
    with pytest.raises(VectorStoreError, match="vector size"):
        await store.upsert_chunks(uuid.uuid4(), embedding_model="fake-hash-v1", dim=64, chunks=bad)
    with pytest.raises(VectorStoreError, match="vector size"):
        await store.search(
            uuid.uuid4(), embedding_model="fake-hash-v1", dim=64, vector=[0.1], limit=5
        )


async def test_search_count_and_delete_always_filter_on_the_tenant() -> None:
    store, client = _store()
    tenant, document = uuid.uuid4(), uuid.uuid4()
    client.existing.add(collection_name("fake-hash-v1", 64))
    await store.search(tenant, embedding_model="fake-hash-v1", dim=64, vector=[0.0] * 64, limit=5)
    await store.count_document(tenant, document, embedding_model="fake-hash-v1", dim=64)
    await store.delete_document(tenant, document)
    (query,) = [kw for name, kw in client.calls if name == "query_points"]
    (count,) = [kw for name, kw in client.calls if name == "count"]
    deletes = [kw for name, kw in client.calls if name == "delete"]
    assert _tenant_values(query["query_filter"]) == [str(tenant)]
    assert set(query["with_payload"]) == PAYLOAD_KEYS
    assert query["with_vectors"] is False
    assert _tenant_values(count["count_filter"]) == [str(tenant)]
    # Deletion goes to chunk collections only, each with the tenant and document filter.
    assert [d["collection_name"] for d in deletes] == [collection_name("fake-hash-v1", 64)]
    flt = deletes[0]["points_selector"].filter
    assert _tenant_values(flt) == [str(tenant)]
    assert [c.match.value for c in flt.must if c.key == "document_id"] == [str(document)]


async def test_search_drops_points_of_another_tenant_model_or_malformed_points() -> None:
    store, client = _store(QdrantAccess.READ_ONLY)
    tenant, other, document = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    client.existing.add(collection_name("fake-hash-v1", 64))
    good = chunk_id(document, 0)
    model = "fake-hash-v1"

    def point(payload: dict[str, Any], score: float = 0.9) -> Any:
        return SimpleNamespace(payload=payload, score=score)

    client.points = [
        point({"tenant_id": str(tenant), "document_id": str(document), "chunk_id": str(good),
               "chunk_index": 0, "embedding_model": model}),
        point({"tenant_id": str(other), "document_id": str(document), "chunk_id": str(good),
               "chunk_index": 0, "embedding_model": model}),
        # G2.3: a point recorded for another model is never returned, even in this collection.
        point({"tenant_id": str(tenant), "document_id": str(document), "chunk_id": str(good),
               "chunk_index": 0, "embedding_model": "fastembed/BAAI/bge-small-en-v1.5"}),
        point({"tenant_id": str(tenant), "document_id": str(document), "chunk_id": str(good),
               "chunk_index": 0}),
        point({"tenant_id": str(tenant), "document_id": "not-a-uuid", "chunk_id": str(good),
               "chunk_index": 0, "embedding_model": model}),
        point({"tenant_id": str(tenant)}),
        point({}),
    ]  # fmt: skip
    hits = await store.search(
        tenant, embedding_model="fake-hash-v1", dim=64, vector=[0.0] * 64, limit=5
    )
    assert [(h.chunk_id, h.document_id) for h in hits] == [(good, document)]


async def test_search_without_a_collection_returns_nothing() -> None:
    store, client = _store(QdrantAccess.READ_ONLY)
    hits = await store.search(
        uuid.uuid4(), embedding_model="fake-hash-v1", dim=64, vector=[0.0] * 64, limit=5
    )
    assert hits == []
    assert [name for name, _ in client.calls] == ["collection_exists"]


# ================================================================== task wiring


def test_document_tasks_are_reviewed_tenant_tasks_on_the_ingest_queue() -> None:
    app = create_celery_app(build_settings())
    for name in (INGEST_TASK, DEINDEX_TASK, REINDEX_TASK):
        spec = tenant_task_spec(name)
        assert spec is not None
        assert spec.purpose.value == "task.document_ingestion"
        assert (spec.enqueue_permission, spec.allow_api_key) == ("documents:write", True)
        assert app.amqp.router.route({}, name)["queue"].name == "ingest"
    # Other tenant tasks keep their queue.
    assert app.amqp.router.route({}, "nexus.tenant.diagnostic")["queue"].name == "default"


@pytest.mark.parametrize(
    "value",
    [None, 1, "", "not-a-uuid", str(uuid.uuid4()).upper(), "{" + str(uuid.uuid4()) + "}",
     uuid.uuid4().hex],
)  # fmt: skip
def test_document_ids_in_messages_must_be_canonical(value: object) -> None:
    with pytest.raises(TenantTaskRejected, match="invalid_document_id"):
        _document_id(value)
    ident = uuid.uuid4()
    assert _document_id(str(ident)) == ident


def test_publishing_through_a_given_app_uses_the_principal_tenant() -> None:
    sent: list[dict[str, Any]] = []

    class FakeApp:
        def send_task(self, name: str, **options: Any) -> None:
            sent.append({"name": name, **options})

    tenant = uuid.uuid4()
    principal = Principal.for_user_session(
        tenant_id=tenant, user_id=uuid.uuid4(), membership_id=uuid.uuid4(),
        session_id=uuid.uuid4(), role="member", role_rank=40,
        role_permissions={"documents:write"},
    )  # fmt: skip
    task = SimpleNamespace(name=INGEST_TASK)
    document = str(uuid.uuid4())
    enqueue_tenant_task(task, principal, celery_app=FakeApp(), document_id=document)
    (message,) = sent
    assert message["name"] == INGEST_TASK
    assert message["kwargs"] == {"tenant_id": str(tenant), "document_id": document}
    assert message["ignore_result"] is True
    reader = Principal.for_user_session(
        tenant_id=tenant, user_id=uuid.uuid4(), membership_id=uuid.uuid4(),
        session_id=uuid.uuid4(), role="viewer", role_rank=10,
        role_permissions={"documents:read"},
    )  # fmt: skip
    with pytest.raises(AuthorizationDenied, match="missing_permission"):
        enqueue_tenant_task(task, reader, celery_app=FakeApp(), document_id=document)
    assert len(sent) == 1
