"""G3.5 C: range indexing decisions, settings and embedder threads (no infrastructure).

The database is replaced by an in-memory fake of the few repository calls ``index_range`` makes,
so every branch (stale, duplicate, republish, deleted, integrity) is exercised deterministically.
The real database guard, the chain and resumption are covered in
``tests/integration/test_documents_ingestion_ranges.py``.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from nexus.core.config import ConfigurationError
from nexus.modules.documents import repository as repo
from nexus.modules.documents.embeddings import FakeEmbedder, FastEmbedEmbedder, build_embedder
from nexus.modules.documents.ingestion import DocumentIngestor, IngestionError, chunk_id
from nexus.tasks.documents import _start
from nexus.tasks.tenancy import TenantTaskRejected
from tests.conftest import build_settings

TENANT, DOC = uuid.uuid4(), uuid.uuid4()
EMBEDDER = FakeEmbedder()


class FakeDb:
    def __init__(self, total: int, indexed: int, *, status: str = "processing") -> None:
        self.state = SimpleNamespace(
            status=status, deleted=False, attempts=1,
            embedding_model=EMBEDDER.model_id, embedding_dim=EMBEDDER.dim,
        )  # fmt: skip
        self.progress = repo.IngestionProgress(
            total_chunks=total, indexed_chunks=indexed, screening_version="screen-v2",
            trust_level="clean", instruction_findings=0, flagged_chunks=0, superseded=False,
        )  # fmt: skip
        self.chunks = [self._row(i) for i in range(total)]
        self.ready: list[int] = []
        self.trust: list[str] = []
        self.history: list[str] = []
        self.cancelled = False

    @staticmethod
    def _row(i: int) -> repo.StoredChunkRow:
        text = f"chunk {i}"
        return repo.StoredChunkRow(
            id=chunk_id(DOC, i), chunk_index=i, char_start=i * 10, char_end=i * 10 + len(text),
            content=text, content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        )  # fmt: skip

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def lock(session: Any, document_id: uuid.UUID) -> Any:
            return self.state

        async def get_progress(session: Any, document_id: uuid.UUID) -> Any:
            return self.progress

        async def chunk_range(session: Any, document_id: uuid.UUID, *, start: int, end: int) -> Any:
            return self.chunks[start:end]

        async def advance(session: Any, document_id: uuid.UUID, *, start: int, end: int) -> bool:
            if self.progress.indexed_chunks != start:
                return False
            self.progress = _replace(self.progress, end)
            return True

        async def touch(session: Any, document_id: uuid.UUID) -> bool:
            return True

        async def insert_trust(session: Any, document_id: uuid.UUID, **kwargs: Any) -> bool:
            self.trust.append(kwargs["trust_level"])
            return True

        async def insert_history(session: Any, document_id: uuid.UUID, **kwargs: Any) -> None:
            self.history.append(kwargs["trust_after"])

        async def set_ready(session: Any, document_id: uuid.UUID, *, chunk_count: int) -> bool:
            self.ready.append(chunk_count)
            self.state.status = "ready"
            return True

        async def set_cancelled(session: Any, document_id: uuid.UUID) -> bool:
            self.cancelled = True
            return True

        for name, fn in {
            "lock_ingestion": lock, "get_progress": get_progress, "chunk_range": chunk_range,
            "advance_progress": advance, "touch_processing": touch, "insert_trust": insert_trust,
            "set_ready": set_ready,
            "insert_history": insert_history, "set_cancelled": set_cancelled,
        }.items():  # fmt: skip
            monkeypatch.setattr(repo, name, fn)


def _replace(progress: repo.IngestionProgress, indexed: int) -> repo.IngestionProgress:
    fields = {f: getattr(progress, f) for f in repo.IngestionProgress.__dataclass_fields__}
    return repo.IngestionProgress(**{**fields, "indexed_chunks": indexed})


class Vectors:
    def __init__(self) -> None:
        self.points: list[int] = []
        self.deleted = False

    async def upsert_chunks(self, tenant_id: uuid.UUID, **kwargs: Any) -> None:
        self.points.extend(c.chunk_index for c in kwargs["chunks"])

    async def delete_document(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
        self.deleted = True


@asynccontextmanager
async def transaction() -> Any:
    yield None


def ingestor(vectors: Vectors, range_chunks: int = 10) -> DocumentIngestor:
    storage: Any = object()
    vector_store: Any = vectors
    return DocumentIngestor(
        storage, vector_store, EMBEDDER, chunk_size=1200, chunk_overlap=150,
        range_chunks=range_chunks,
    )  # fmt: skip


# ================================================================== index_range


async def test_a_range_advances_the_checkpoint_and_asks_for_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb(total=25, indexed=10)
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).index_range(TENANT, DOC, 10, transaction)
    assert result["status"] == "continued"
    assert result["next_start"] == 20
    assert vectors.points == list(range(10, 20))
    assert db.progress.indexed_chunks == 20
    assert db.ready == []  # not finished yet


async def test_the_last_range_records_trust_and_marks_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb(total=25, indexed=20)
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).index_range(TENANT, DOC, 20, transaction)
    assert result["status"] == "ready"
    assert vectors.points == list(range(20, 25))
    assert (db.ready, db.trust, db.history) == ([25], ["clean"], ["clean"])
    assert db.progress.indexed_chunks == 25


async def test_a_stale_range_is_skipped_without_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb(total=40, indexed=30)
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).index_range(TENANT, DOC, 10, transaction)
    assert result == {"status": "skipped", "reason": "checkpoint_moved"}
    assert vectors.points == []


async def test_a_redelivered_range_republishes_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The range committed but the worker died before publishing: the chain must not stall."""
    db = FakeDb(total=40, indexed=20)
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).index_range(TENANT, DOC, 10, transaction)
    assert (result["status"], result["next_start"]) == ("continued", 20)
    assert vectors.points == []  # nothing embedded again


@pytest.mark.parametrize("status", ["ready", "failed", "pending", "cancelled"])
async def test_a_range_of_an_ingestion_that_is_not_processing_is_skipped(
    status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = FakeDb(total=40, indexed=10, status=status)
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).index_range(TENANT, DOC, 10, transaction)
    assert result == {"status": "skipped", "reason": f"ingestion_{status}"}
    assert vectors.points == []


async def test_a_deleted_document_is_cancelled_and_de_indexed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb(total=40, indexed=10)
    db.state.deleted = True
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).index_range(TENANT, DOC, 10, transaction)
    assert result == {"status": "cancelled"}
    assert db.cancelled
    assert vectors.deleted
    assert vectors.points == []


async def test_a_corrupt_stored_chunk_fails_the_range(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb(total=30, indexed=10)
    row = db.chunks[15]
    db.chunks[15] = repo.StoredChunkRow(**{
        f: getattr(row, f) for f in repo.StoredChunkRow.__dataclass_fields__
    } | {"content_sha256": "0" * 64})  # fmt: skip
    db.install(monkeypatch)
    vectors = Vectors()
    with pytest.raises(IngestionError) as raised:
        await ingestor(vectors).index_range(TENANT, DOC, 10, transaction)
    assert (raised.value.code, raised.value.retryable) == ("chunk_integrity_failed", False)
    assert vectors.points == []
    assert db.progress.indexed_chunks == 10


async def test_a_range_started_with_another_model_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb(total=30, indexed=10)
    db.state.embedding_model = "fastembed/BAAI/bge-small-en-v1.5"
    db.install(monkeypatch)
    with pytest.raises(IngestionError) as raised:
        await ingestor(Vectors()).index_range(TENANT, DOC, 10, transaction)
    assert raised.value.code == "embedding_model_changed"


async def test_the_checkpoint_lost_to_a_duplicate_stops_this_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb(total=40, indexed=10)
    db.install(monkeypatch)

    class Racing(Vectors):
        async def upsert_chunks(self, tenant_id: uuid.UUID, **kwargs: Any) -> None:
            await super().upsert_chunks(tenant_id, **kwargs)
            db.progress = _replace(db.progress, 20)  # a duplicate delivery committed first

    result = await ingestor(Racing()).index_range(TENANT, DOC, 10, transaction)
    assert result == {"status": "skipped", "reason": "checkpoint_moved", "attempts": 1}


# ================================================================== task payload and settings


@pytest.mark.parametrize("value", [-1, 1_000_001, "10", 1.0, True, None])
def test_a_range_start_must_be_a_plain_bounded_integer(value: Any) -> None:
    with pytest.raises(TenantTaskRejected):
        _start(value)


def test_range_and_thread_settings_have_safe_defaults_and_bounds() -> None:
    settings = build_settings()
    assert (settings.ingest_range_chunks, settings.embedding_threads) == (512, 4)
    for field, bad in (("ingest_range_chunks", 63), ("embedding_threads", 0),
                       ("embedding_threads", 33)):  # fmt: skip
        with pytest.raises(ValidationError):
            build_settings(**{field: bad})


def test_the_configured_thread_count_reaches_the_model(tmp_path: Path) -> None:
    settings = build_settings(
        embedding_provider="fastembed", embedding_cache_dir=str(tmp_path), embedding_threads=8
    )
    embedder = build_embedder(settings)
    assert isinstance(embedder, FastEmbedEmbedder)
    assert embedder.threads == 8


@pytest.mark.parametrize("threads", [0, 33, True, 2.0])
def test_an_invalid_thread_count_is_refused(tmp_path: Path, threads: Any) -> None:
    with pytest.raises(ConfigurationError):
        FastEmbedEmbedder(tmp_path, threads=threads)


def test_range_size_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        ingestor(Vectors(), range_chunks=0)


# ================================================================== screen_large (follow-up)


class ScreenDb(FakeDb):
    """A prepared large document: chunks stored, no checkpoint yet."""

    def __init__(self, total: int, *, status: str = "processing") -> None:
        super().__init__(total, 0, status=status)
        self.screened = self.progress
        self.progress = None  # type: ignore[assignment]
        self.inserts: list[dict[str, Any]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().install(monkeypatch)

        async def stored_chunks(session: Any, document_id: uuid.UUID) -> Any:
            return list(self.chunks)

        async def insert_progress(session: Any, document_id: uuid.UUID, **kwargs: Any) -> None:
            self.inserts.append(kwargs)
            current: Any = self.progress  # None until the first insert (see __init__)
            if current is None:  # ON CONFLICT DO NOTHING
                self.progress = _replace(self.screened, 0)

        monkeypatch.setattr(repo, "stored_chunks", stored_chunks)
        monkeypatch.setattr(repo, "insert_progress", insert_progress)


async def test_screening_a_large_document_creates_its_checkpoint_and_writes_no_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = ScreenDb(total=25)
    db.install(monkeypatch)
    vectors = Vectors()
    result = await ingestor(vectors).screen_large(TENANT, DOC, transaction)
    assert result == {
        "status": "continued", "next_start": 0, "indexed": 0, "total": 25, "attempts": 1,
    }  # fmt: skip
    (insert,) = db.inserts
    assert (insert["total_chunks"], insert["trust_level"]) == (25, "clean")
    assert vectors.points == []  # screening never embeds or indexes
    assert (db.ready, db.trust) == ([], [])  # and never finishes a document


async def test_no_range_runs_before_the_screening_result_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = ScreenDb(total=25)
    db.install(monkeypatch)
    vectors = Vectors()
    worker = ingestor(vectors)
    # A range message that arrives first (forged, duplicated or out of order) does nothing.
    assert await worker.index_range(TENANT, DOC, 0, transaction) == {
        "status": "skipped", "reason": "no_progress",
    }  # fmt: skip
    assert vectors.points == []
    await worker.screen_large(TENANT, DOC, transaction)
    assert (await worker.index_range(TENANT, DOC, 0, transaction))["status"] == "continued"
    assert vectors.points == list(range(10))


async def test_a_duplicate_screening_task_resumes_at_the_checkpoint_without_screening_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = ScreenDb(total=25)
    db.install(monkeypatch)
    worker = ingestor(Vectors())
    await worker.screen_large(TENANT, DOC, transaction)
    db.progress = _replace(db.progress, 20)  # two ranges were indexed meanwhile
    again = await worker.screen_large(TENANT, DOC, transaction)
    assert (again["status"], again["next_start"]) == ("continued", 20)
    assert len(db.inserts) == 1  # the document was screened exactly once


@pytest.mark.parametrize("status", ["ready", "failed", "cancelled", "pending"])
async def test_screening_runs_only_while_the_ingestion_is_processing(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    db = ScreenDb(total=25, status=status)
    db.install(monkeypatch)
    result = await ingestor(Vectors()).screen_large(TENANT, DOC, transaction)
    assert result == {"status": "skipped", "reason": f"ingestion_{status}"}
    assert db.inserts == []


async def test_screening_a_deleted_document_cancels_and_de_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = ScreenDb(total=25)
    db.state.deleted = True
    db.install(monkeypatch)
    vectors = Vectors()
    assert await ingestor(vectors).screen_large(TENANT, DOC, transaction) == {"status": "cancelled"}
    assert (db.cancelled, vectors.deleted, db.inserts) == (True, True, [])


async def test_screening_checks_the_stored_chunks_first(monkeypatch: pytest.MonkeyPatch) -> None:
    db = ScreenDb(total=25)
    db.chunks[7] = repo.StoredChunkRow(
        id=db.chunks[7].id, chunk_index=7, char_start=70, char_end=77,
        content="tampered", content_sha256=db.chunks[7].content_sha256,
    )  # fmt: skip
    db.install(monkeypatch)
    with pytest.raises(IngestionError) as failure:
        await ingestor(Vectors()).screen_large(TENANT, DOC, transaction)
    assert (failure.value.code, failure.value.retryable) == ("chunk_integrity_failed", False)
    assert db.inserts == []


async def test_a_screening_message_for_a_small_document_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = ScreenDb(total=8)  # fits one range of 10
    db.install(monkeypatch)
    result = await ingestor(Vectors()).screen_large(TENANT, DOC, transaction)
    assert result == {"status": "skipped", "reason": "not_a_large_document"}
    assert db.inserts == []
