"""G2.9: DocumentIngestor.reindex decisions, integrity checks and failure handling (no I/O).

The repository and the vector store are fakes; the real pipeline (worker, RLS, Qdrant) is covered by
``tests/integration/test_documents_reindex.py``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from nexus.core.vectorstore import VectorStoreError, VectorStoreUnavailableError
from nexus.modules.documents import repository as repo
from nexus.modules.documents.chunking import chunk_text
from nexus.modules.documents.embeddings import EmbeddingError, FakeEmbedder
from nexus.modules.documents.ingestion import DocumentIngestor, IngestionError, chunk_id

TENANT, DOC = uuid.uuid4(), uuid.uuid4()
TEXT = "\n\n".join(f"Section {i}. " + "word " * 300 for i in range(4))  # several chunks


def rows_for(text: str = TEXT) -> list[repo.StoredChunkRow]:
    return [
        repo.StoredChunkRow(
            id=chunk_id(DOC, c.index), chunk_index=c.index, char_start=c.start, char_end=c.end,
            content=c.text, content_sha256=hashlib.sha256(c.text.encode()).hexdigest(),
        )
        for c in chunk_text(text, size=1200, overlap=150)
    ]  # fmt: skip


ROWS = rows_for()


def state(**overrides: Any) -> repo.IngestionState:
    values: dict[str, Any] = {
        "status": "ready", "attempts": 1, "chunk_size": 1200, "chunk_overlap": 150,
        "embedding_model": FakeEmbedder.model_id, "embedding_dim": FakeEmbedder.dim,
        "chunk_count": len(ROWS), "updated_at": datetime.now(UTC), "deleted": False,
        "storage_key": "k", "content_sha256": "0" * 64,
    }  # fmt: skip
    values.update(overrides)
    return repo.IngestionState(**values)


class Vectors:
    def __init__(self, points: int = 0) -> None:
        self.points: set[uuid.UUID] = {r.id for r in ROWS[:points]}
        self.upserted: list[uuid.UUID] = []
        self.deleted: list[uuid.UUID] = []
        self.fail_upsert: Exception | None = None
        self.fail_count: Exception | None = None
        self.extra = 0

    async def count_document(self, tenant_id: uuid.UUID, document_id: uuid.UUID, **_: Any) -> int:
        assert (tenant_id, document_id) == (TENANT, DOC)
        if self.fail_count:
            raise self.fail_count
        return len(self.points) + self.extra

    async def upsert_chunks(self, tenant_id: uuid.UUID, *, chunks: Sequence[Any], **_: Any) -> None:
        assert tenant_id == TENANT
        if self.fail_upsert:
            raise self.fail_upsert
        for c in chunks:
            self.upserted.append(c.chunk_id)
            self.points.add(c.chunk_id)  # an upsert overwrites: no duplicates

    async def delete_document(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
        self.deleted.append(document_id)
        self.points.clear()


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Scripted repository: ``states`` are returned by successive locks."""
    fake: dict[str, Any] = {
        "states": [state(), state()], "rows": list(ROWS), "locks": 0,
        # G2.10: the document's trust level (None = never screened) and recorded screenings.
        "trust": "clean", "screenings": [],
    }  # fmt: skip

    async def lock(session: Any, document_id: uuid.UUID) -> Any:
        fake["locks"] += 1
        states = fake["states"]
        return states.pop(0) if len(states) > 1 else states[0]

    async def stored(session: Any, document_id: uuid.UUID) -> list[repo.StoredChunkRow]:
        return list(fake["rows"])

    async def lock_trust(session: Any, document_id: uuid.UUID) -> str | None:
        return fake["trust"]  # type: ignore[no-any-return]

    async def insert_trust(session: Any, document_id: uuid.UUID, **values: Any) -> bool:
        fake["screenings"].append(values)
        if fake["trust"] is not None:
            return False  # never overwritten
        fake["trust"] = values["trust_level"]
        return True

    monkeypatch.setattr(repo, "lock_ingestion", lock)
    monkeypatch.setattr(repo, "stored_chunks", stored)
    monkeypatch.setattr(repo, "lock_trust", lock_trust)
    monkeypatch.setattr(repo, "insert_trust", insert_trust)
    return fake


@asynccontextmanager
async def transaction() -> AsyncIterator[None]:
    yield None


def ingestor(vectors: Any, embedder: Any = None) -> DocumentIngestor:
    storage: Any = object()  # re-indexing never reads object storage
    emb = FakeEmbedder() if embedder is None else embedder
    return DocumentIngestor(storage, vectors, emb, chunk_size=1200, chunk_overlap=150)


async def run(vectors: Any, **kw: Any) -> dict[str, Any]:
    tx: Any = transaction
    return await ingestor(vectors, **kw).reindex(TENANT, DOC, tx)


# ================================================================== success and idempotency


async def test_missing_vectors_are_rebuilt_from_stored_chunks(db: dict[str, Any]) -> None:
    vectors = Vectors(points=0)
    result = await run(vectors)
    assert result == {"status": "reindexed", "chunks": len(ROWS), "points_before": 0,
                      "points_after": len(ROWS), "trust_level": "clean",
                      "screened": False}  # fmt: skip
    assert db["screenings"] == []  # an existing screening record is left alone
    assert vectors.upserted == [r.id for r in ROWS]  # the stored chunk ids, in order
    assert vectors.deleted == []


async def test_partial_vectors_are_completed(db: dict[str, Any]) -> None:
    vectors = Vectors(points=2)
    result = await run(vectors)
    assert (result["points_before"], result["points_after"]) == (2, len(ROWS))


async def test_repeating_on_complete_vectors_changes_nothing(db: dict[str, Any]) -> None:
    vectors = Vectors(points=len(ROWS))
    first = await run(vectors)
    db["states"] = [state(), state()]
    second = await run(vectors)
    assert first["points_before"] == first["points_after"] == len(ROWS)
    assert second == first
    assert vectors.points == {r.id for r in ROWS}  # same ids, no duplicates


# ================================================================== eligibility


async def test_an_unknown_document_is_not_found(db: dict[str, Any]) -> None:
    db["states"] = [None]
    vectors = Vectors()
    assert await run(vectors) == {"status": "not_found"}
    assert vectors.upserted == []


@pytest.mark.parametrize("status", ["pending", "processing", "failed", "cancelled"])
async def test_documents_that_are_not_ready_are_never_made_searchable(
    db: dict[str, Any], status: str
) -> None:
    db["states"] = [state(status=status)]
    vectors = Vectors()
    assert await run(vectors) == {"status": "skipped", "reason": f"ingestion_{status}"}
    assert vectors.upserted == []


async def test_a_deleted_document_is_skipped(db: dict[str, Any]) -> None:
    db["states"] = [state(deleted=True)]
    vectors = Vectors()
    assert await run(vectors) == {"status": "skipped", "reason": "deleted"}
    assert vectors.upserted == []


# ================================================================== embedding consistency


@pytest.mark.parametrize(
    "overrides",
    [{"embedding_model": None}, {"embedding_dim": None}, {"chunk_count": None}],
)
async def test_missing_index_metadata_fails_safely(
    db: dict[str, Any], overrides: dict[str, Any]
) -> None:
    db["states"] = [state(**overrides)]
    vectors = Vectors()
    with pytest.raises(IngestionError) as raised:
        await run(vectors)
    assert (raised.value.code, raised.value.retryable) == ("index_metadata_missing", False)
    assert vectors.upserted == []


@pytest.mark.parametrize(
    "overrides",
    [{"embedding_model": "fastembed/BAAI/bge-small-en-v1.5"}, {"embedding_dim": 384}],
    ids=["other-model", "other-dimension"],
)
async def test_a_different_embedding_model_or_size_is_refused(
    db: dict[str, Any], overrides: dict[str, Any]
) -> None:
    db["states"] = [state(**overrides)]
    vectors = Vectors()
    with pytest.raises(IngestionError) as raised:
        await run(vectors)
    assert (raised.value.code, raised.value.retryable) == ("embedding_model_mismatch", False)
    assert vectors.upserted == []  # never mixes two models' vectors


async def test_no_embedder_or_no_vector_store_fails_safely(db: dict[str, Any]) -> None:
    storage: Any = object()
    vectors: Any = Vectors()
    tx: Any = transaction
    with pytest.raises(IngestionError, match="embedding_not_configured"):
        await DocumentIngestor(storage, vectors, None, chunk_size=1200,
                               chunk_overlap=150).reindex(TENANT, DOC, tx)  # fmt: skip
    with pytest.raises(IngestionError, match="vector_store_not_configured"):
        await DocumentIngestor(storage, None, FakeEmbedder(), chunk_size=1200,
                               chunk_overlap=150).reindex(TENANT, DOC, tx)  # fmt: skip


# ================================================================== integrity


def _corrupt(kind: str) -> list[repo.StoredChunkRow]:
    rows = list(ROWS)
    first, rest = rows[0], rows[1:]
    extra = dataclasses.replace(rows[-1], chunk_index=len(rows), id=chunk_id(DOC, len(rows)))
    variants = {
        "missing": rows[:-1],
        "extra": [*rows, extra],
        "gap": [first, *(dataclasses.replace(r, chunk_index=r.chunk_index + 1) for r in rest)],
        "wrong_id": [dataclasses.replace(first, id=uuid.uuid4()), *rest],
        "other_document_id": [dataclasses.replace(first, id=chunk_id(uuid.uuid4(), 0)), *rest],
        "hash": [dataclasses.replace(first, content=first.content[:-1] + "X"), *rest],
        "span": [dataclasses.replace(first, char_end=first.char_end + 5), *rest],
        "empty": [dataclasses.replace(first, content="", char_end=first.char_start), *rest],
    }
    return variants[kind]


@pytest.mark.parametrize(
    "kind", ["missing", "extra", "gap", "wrong_id", "other_document_id", "hash", "span", "empty"]
)
async def test_corrupt_stored_chunks_fail_the_document_and_are_never_skipped(
    db: dict[str, Any], kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    db["rows"] = _corrupt(kind)
    vectors = Vectors(points=1)
    with pytest.raises(IngestionError) as raised:
        await run(vectors)
    assert (raised.value.code, raised.value.retryable) == ("chunk_integrity_failed", False)
    assert vectors.upserted == []  # nothing written from inconsistent data
    assert "word word" not in caplog.text  # integrity logs carry no chunk text


# ================================================================== failures


async def test_an_embedding_failure_is_final_and_writes_nothing(db: dict[str, Any]) -> None:
    class Broken(FakeEmbedder):
        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            raise EmbeddingError("broken")

    vectors = Vectors()
    with pytest.raises(IngestionError) as raised:
        await run(vectors, embedder=Broken())
    assert (raised.value.code, raised.value.retryable) == ("embedding_failed", False)
    assert vectors.upserted == []


@pytest.mark.parametrize("where", ["upsert", "count"])
async def test_a_vector_store_outage_is_retryable(db: dict[str, Any], where: str) -> None:
    vectors = Vectors()
    setattr(vectors, f"fail_{where}", VectorStoreUnavailableError("down"))
    with pytest.raises(IngestionError) as raised:
        await run(vectors)
    assert (raised.value.code, raised.value.retryable) == ("vector_store_unavailable", True)


async def test_a_vector_store_refusal_is_final(db: dict[str, Any]) -> None:
    vectors = Vectors()
    vectors.fail_upsert = VectorStoreError("refused")
    with pytest.raises(IngestionError) as raised:
        await run(vectors)
    assert (raised.value.code, raised.value.retryable) == ("vector_store_rejected", False)


async def test_a_document_deleted_during_reindex_loses_its_vectors_again(
    db: dict[str, Any],
) -> None:
    db["states"] = [state(), state(deleted=True)]
    vectors = Vectors()
    assert await run(vectors) == {"status": "cancelled", "reason": "deleted_during_reindex"}
    assert vectors.upserted  # written, then
    assert vectors.deleted == [DOC]  # removed through the de-index path
    assert vectors.points == set()


async def test_too_few_points_after_upload_is_retryable_and_too_many_is_reported(
    db: dict[str, Any],
) -> None:
    class Lossy(Vectors):
        async def upsert_chunks(self, tenant_id: uuid.UUID, *, chunks: Sequence[Any],
                                **kw: Any) -> None:  # fmt: skip
            await super().upsert_chunks(tenant_id, chunks=chunks[:-1], **kw)  # one is lost

    with pytest.raises(IngestionError) as raised:
        await run(Lossy())
    assert (raised.value.code, raised.value.retryable) == ("vector_count_mismatch", True)
    db["states"] = [state(), state()]
    excess = Vectors()
    excess.extra = 1  # a point this document should not have: reported, not deleted
    with pytest.raises(IngestionError) as raised:
        await run(excess)
    assert (raised.value.code, raised.value.retryable) == ("vector_count_mismatch", False)
    assert excess.deleted == []
