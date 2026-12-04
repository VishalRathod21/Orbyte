"""Document ingestion, de-indexing and re-indexing (G2.2, G2.9, G2.10; ADR-0025/0032/0033).

Runs only in the worker, inside a tenant task, so every database transaction is confined to one
tenant by row-level security and the vector store holds the admin key. Each step is idempotent, so
a retry, a redelivered message or a duplicate job is harmless:

1. **Claim** (one transaction, row locked): a deleted document is cancelled and de-indexed; a
   ``ready``, ``failed`` or ``cancelled`` ingestion is left alone; otherwise the attempt is marked
   ``processing`` and the chunking and embedding parameters are frozen on the first attempt.
2. **Read** the original bytes through ``ObjectStorage`` and verify their SHA-256 against the
   document record.
3. **Chunk** deterministically. Chunk ids are derived from the document id and position, and rows
   are inserted with ``ON CONFLICT DO NOTHING``; the stored chunks are then compared with the
   computed ones.
4. **Embed and upsert** the vectors. A point's id is its chunk's id, so a retry overwrites the same
   points. Payloads hold identifiers only. Embedding runs off the event loop; the embedder itself
   caps each inference at ``MAX_BATCH`` (8) texts (G2.3).
5. **Finish** (one transaction, row locked): if the document was deleted meanwhile, cancel and
   de-index; otherwise mark ``ready`` with the chunk count **and record the screening result**
   (G2.10) in the same transaction, so no document becomes searchable unscreened.

**Ranges (G3.5 C, ADR-0038).** A document of more than ``range_chunks`` chunks is indexed in
ranges. The ingest task screens the whole document, records the result and a checkpoint at zero
(``document_ingestion_progress``), indexes the first range and returns ``continued``; the task
layer then chains one :meth:`index_range` task per further range on the ``ingest_bulk`` queue.
Each range advances the checkpoint with a compare-and-set, the last one in the same transaction
that records the screening result and marks the document ``ready``. A retry or a new attempt
resumes at the checkpoint instead of re-embedding the document; of two duplicate deliveries of a
range only one advances it (the other's work is idempotent upserts of the same points). A smaller
document is still ingested in one task, exactly as before.

**Screening (G2.10).** After chunking, the canonical text and every chunk are screened with the
same deterministic rules that run at query time (``screening.screen_document``). The text, chunks
and offsets are never changed: screening only produces counts, recorded as the document's trust
level (``clean`` or ``flagged``). An existing trust record is never overwritten, so a retry, a
redelivery or a re-index can't change a review decision.

Failures raise :class:`IngestionError` with a fixed code. ``retryable`` codes may succeed on a
later attempt; the task layer decides between retrying and recording the failure.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.storage import ObjectNotFoundError, ObjectStorage
from nexus.core.tenancy import AsyncSession
from nexus.core.vectorstore import (
    ChunkVector,
    TenantVectorStore,
    VectorStoreError,
    VectorStoreUnavailableError,
)
from nexus.modules.documents import repository as repo
from nexus.modules.documents.chunking import chunk_text, normalize
from nexus.modules.documents.embeddings import (
    Embedder,
    EmbeddingError,
    EmbeddingModelUnavailableError,
)
from nexus.modules.documents.screening import DocumentScreening, screen_document

log = get_logger(__name__)

Transaction = Callable[[], AbstractAsyncContextManager[AsyncSession]]

MAX_CHUNKS: Final = 200_000
INSERT_BATCH: Final = 1000
# Chunks embedded and upserted together. The embedder splits them into inference calls of at most
# 8 texts (embeddings.MAX_BATCH); this only sets how many points go to the vector store at once.
INDEX_BATCH: Final = 64
# Chunks indexed per task for a large document (settings.ingest_range_chunks overrides it).
DEFAULT_RANGE_CHUNKS: Final = 512
# Chunk ids are deterministic so that a retry finds (and the vector store overwrites) the same ones.
_CHUNK_NAMESPACE: Final = uuid.UUID("6f1c2e4a-9b7d-5c3e-8a1f-2d4b6c8e0a17")


class IngestionError(Exception):
    """An ingestion attempt failed. ``code`` is fixed and safe to record; nothing else is."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def chunk_id(document_id: uuid.UUID, index: int) -> uuid.UUID:
    return uuid.uuid5(_CHUNK_NAMESPACE, f"{document_id}:{index}")


class DocumentIngestor:
    def __init__(
        self,
        storage: ObjectStorage,
        vectors: TenantVectorStore | None,
        embedder: Embedder | None,
        *,
        chunk_size: int,
        chunk_overlap: int,
        range_chunks: int = DEFAULT_RANGE_CHUNKS,
    ) -> None:
        if range_chunks < 1:
            raise ValueError("range_chunks must be positive")
        self.storage = storage
        self.vectors = vectors
        self.embedder = embedder
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.range_chunks = range_chunks

    # ------------------------------------------------------------------ ingest

    async def ingest(  # noqa: PLR0911, PLR0912 - one branch per lifecycle outcome
        self,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        transaction: Transaction,
        *,
        expect_attempts: int | None = None,
    ) -> dict[str, Any]:
        """Ingest (or resume) one document.

        ``expect_attempts`` (Milestone 5, a recovery re-publication): run only the attempt the
        reconciler meant: the ingestion still ``pending`` with that attempt count, or the
        ``processing`` attempt that this message itself started (its own retry or redelivery).
        Anything else means a newer request took over, and this message does nothing."""
        embedder = self.embedder
        if embedder is None:
            # This process has no embedder (only the ingest-worker has one). The ingestion stays
            # pending, so a correctly configured worker can still process it.
            raise IngestionError("embedding_not_configured", retryable=False)
        async with transaction() as session:
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                return {"status": "not_found"}
            if state.deleted:
                await repo.set_cancelled(session, document_id)
            elif state.status in {"ready", "failed", "cancelled"}:
                return {"status": state.status, "skipped": True}
            elif expect_attempts is not None and (state.status, state.attempts) not in {
                ("pending", expect_attempts),
                ("processing", expect_attempts + 1),
            }:
                return {"status": state.status, "skipped": True, "reason": "superseded"}
            else:
                params = await repo.start_attempt(
                    session,
                    document_id,
                    chunk_size=self.chunk_size,
                    chunk_overlap=self.chunk_overlap,
                    embedding_model=embedder.model_id,
                    embedding_dim=embedder.dim,
                )
        if state.deleted:
            await self._remove_vectors(tenant_id, document_id)
            return {"status": "cancelled"}
        if (params.embedding_model, params.embedding_dim) != (embedder.model_id, embedder.dim):
            # The first attempt used another model: never mix two models' vectors in one document.
            raise IngestionError("embedding_model_changed", retryable=False)

        text = await self._read_text(state.storage_key, state.content_sha256)
        chunks = chunk_text(text, size=params.chunk_size, overlap=params.chunk_overlap)
        if not chunks:
            raise IngestionError("no_content", retryable=False)
        if len(chunks) > MAX_CHUNKS:
            raise IngestionError("too_many_chunks", retryable=False)
        rows = [
            {
                "id": chunk_id(document_id, chunk.index),
                "document_id": document_id,
                "chunk_index": chunk.index,
                "char_start": chunk.start,
                "char_end": chunk.end,
                "content": chunk.text,
                "content_sha256": hashlib.sha256(chunk.text.encode("utf-8")).hexdigest(),
            }
            for chunk in chunks
        ]
        async with transaction() as session:
            for start in range(0, len(rows), INSERT_BATCH):
                await repo.insert_chunks(session, rows[start : start + INSERT_BATCH])
            stored = await repo.chunk_keys(session, document_id)
        expected = [(r["id"], r["chunk_index"], r["content_sha256"]) for r in rows]
        if [(k.id, k.chunk_index, k.content_sha256) for k in stored] != expected:
            raise IngestionError("chunk_mismatch", retryable=False)
        if len(rows) <= self.range_chunks:
            # One task, as before ranges existed. Screening is deterministic (every retry computes
            # the same result) and CPU-bound, so it runs off the event loop.
            screening = await asyncio.to_thread(
                screen_document, text, [str(r["content"]) for r in rows]
            )
            await self._index(tenant_id, document_id, embedder, chunks=rows)
            return await self._finish(
                tenant_id,
                document_id,
                screening=screening,
                chunk_count=len(rows),
                attempts=params.attempts,
                transaction=transaction,
            )
        # A large document (G3.5 follow-up): this task only prepares it. Screening the whole
        # text and embedding the first range used to happen here, on the queue small uploads
        # share, and held them up for about 80 s behind a 10 MiB document. Both now run as
        # their own tasks on the bulk queue. Nothing can be indexed before the screening task
        # has stored its result with the checkpoint (``index_range`` needs that record), so
        # screening still always comes first.
        async with transaction() as session:
            progress = await repo.get_progress(session, document_id)
            await repo.touch_processing(session, document_id)
        if progress is None:
            return {
                "status": "continued",
                "step": "screen",
                "indexed": 0,
                "total": len(rows),
                "attempts": params.attempts,
            }
        if progress.total_chunks != len(rows):
            raise IngestionError("chunk_mismatch", retryable=False)
        # A retry of an ingestion that was already screened: resume at its checkpoint.
        return {
            "status": "continued",
            "next_start": progress.indexed_chunks,
            "indexed": progress.indexed_chunks,
            "total": progress.total_chunks,
            "attempts": params.attempts,
        }

    async def screen_large(
        self, tenant_id: uuid.UUID, document_id: uuid.UUID, transaction: Transaction
    ) -> dict[str, Any]:
        """Screen a prepared large document and create its checkpoint (G3.5 follow-up).

        Runs only while the ingestion is ``processing``. The text is rebuilt from the stored
        chunks (the canonical copy, checked against their hashes), so the result is the same as
        screening the uploaded text. The result is stored with the checkpoint in one statement;
        a duplicate task finds the checkpoint and only asks for the range at it. No vector is
        written here, and no range can run before this has committed.
        """
        if self.embedder is None:
            raise IngestionError("embedding_not_configured", retryable=False)
        async with transaction() as session:
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                return {"status": "not_found"}
            if state.deleted:
                await repo.set_cancelled(session, document_id)
            elif state.status != "processing":
                return {"status": "skipped", "reason": f"ingestion_{state.status}"}
            progress = await repo.get_progress(session, document_id)
            rows = (
                await repo.stored_chunks(session, document_id)
                if progress is None and not state.deleted
                else []
            )
        if state.deleted:
            await self._remove_vectors(tenant_id, document_id)
            return {"status": "cancelled"}
        if progress is None:
            if len(rows) <= self.range_chunks:
                # Not a large document after all (a stale or forged message): nothing to do.
                return {"status": "skipped", "reason": "not_a_large_document"}
            _check_range(document_id, rows, 0, len(rows))
            screening = await asyncio.to_thread(
                screen_document, canonical_text(rows), [r.content for r in rows]
            )
            async with transaction() as session:
                current = await repo.lock_ingestion(session, document_id)
                if current is None or current.deleted or current.status != "processing":
                    return {"status": "skipped", "reason": "ingestion_changed"}
                await repo.insert_progress(
                    session,
                    document_id,
                    total_chunks=len(rows),
                    screening_version=screening.version,
                    trust_level=screening.trust_level,
                    instruction_findings=screening.instruction_findings,
                    flagged_chunks=screening.flagged_chunks,
                    superseded=screening.superseded,
                    flagged_chunk_indexes=screening.flagged_chunk_indexes,
                )
                progress = await repo.get_progress(session, document_id)
                await repo.touch_processing(session, document_id)
            if progress is None or progress.total_chunks != len(rows):
                raise IngestionError("chunk_mismatch", retryable=False)
        return {
            "status": "continued",
            "next_start": progress.indexed_chunks,
            "indexed": progress.indexed_chunks,
            "total": progress.total_chunks,
            "attempts": state.attempts,
        }

    async def index_range(  # noqa: PLR0911 - one return per lifecycle outcome
        self, tenant_id: uuid.UUID, document_id: uuid.UUID, start: int, transaction: Transaction
    ) -> dict[str, Any]:
        """Index the range that begins at checkpoint ``start`` of a large document (G3.5 C).

        Runs only while the ingestion is ``processing`` and its checkpoint is exactly ``start``;
        anything else is a duplicate or stale message and is skipped. The one exception: the
        checkpoint already equals this range's end (a redelivery after the range committed but
        before the next one was published), then the next range is requested again so the chain
        can't stall. Chunks are read back from PostgreSQL (canonical) and checked before embedding.
        """
        embedder = self.embedder
        if embedder is None:
            raise IngestionError("embedding_not_configured", retryable=False)
        rows: list[repo.StoredChunkRow] = []
        progress: repo.IngestionProgress | None = None
        async with transaction() as session:
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                return {"status": "not_found"}
            if state.deleted:
                await repo.set_cancelled(session, document_id)
            elif state.status != "processing":
                return {"status": "skipped", "reason": f"ingestion_{state.status}"}
            else:
                progress = await repo.get_progress(session, document_id)
                if progress is not None and progress.indexed_chunks == start:
                    end = min(start + self.range_chunks, progress.total_chunks)
                    rows = await repo.chunk_range(session, document_id, start=start, end=end)
        if state.deleted:
            await self._remove_vectors(tenant_id, document_id)
            return {"status": "cancelled"}
        if progress is None:
            return {"status": "skipped", "reason": "no_progress"}
        end = min(start + self.range_chunks, progress.total_chunks)
        if progress.indexed_chunks != start:
            if progress.indexed_chunks == end and end < progress.total_chunks:
                return {"status": "continued", "next_start": end, "attempts": state.attempts}
            return {"status": "skipped", "reason": "checkpoint_moved"}
        if (state.embedding_model, state.embedding_dim) != (embedder.model_id, embedder.dim):
            raise IngestionError("embedding_model_changed", retryable=False)
        _check_range(document_id, rows, start, end)
        await self._index(
            tenant_id,
            document_id,
            embedder,
            chunks=[{"id": r.id, "chunk_index": r.chunk_index, "content": r.content} for r in rows],
        )
        result = await self._advance(
            tenant_id,
            document_id,
            progress=progress,
            start=start,
            end=end,
            attempts=state.attempts,
            transaction=transaction,
        )
        return {**result, "attempts": state.attempts}

    async def _advance(
        self,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        progress: repo.IngestionProgress,
        start: int,
        end: int,
        attempts: int,
        transaction: Transaction,
    ) -> dict[str, Any]:
        """Move the checkpoint over an indexed range; the last range also finishes the document."""
        if end >= progress.total_chunks:
            return await self._finish(
                tenant_id,
                document_id,
                screening=_screening_of(progress),
                chunk_count=progress.total_chunks,
                attempts=attempts,
                transaction=transaction,
                advance=(start, end),
            )
        async with transaction() as session:
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                return {"status": "not_found"}
            if state.deleted:
                await repo.set_cancelled(session, document_id)
            elif state.status != "processing":
                return {"status": "skipped", "reason": f"ingestion_{state.status}"}
            elif not await repo.advance_progress(session, document_id, start=start, end=end):
                return {"status": "skipped", "reason": "checkpoint_moved"}
            else:
                await repo.touch_processing(session, document_id)
        if state.deleted:
            await self._remove_vectors(tenant_id, document_id)
            return {"status": "cancelled"}
        return {
            "status": "continued",
            "next_start": end,
            "indexed": end,
            "total": progress.total_chunks,
        }

    async def _finish(
        self,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        screening: DocumentScreening,
        chunk_count: int,
        attempts: int,
        transaction: Transaction,
        advance: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Record the screening result and mark the document ready (one transaction, row locked).

        ``advance``: a large document's last range, whose checkpoint moves in the same transaction.
        """
        async with transaction() as session:
            final = await repo.lock_ingestion(session, document_id)
            if final is None:
                return {"status": "not_found"}
            if final.deleted:
                await repo.set_cancelled(session, document_id)
            elif final.status == "processing":
                if (
                    advance is not None
                    and advance[0] < advance[1]
                    and not await repo.advance_progress(
                        session, document_id, start=advance[0], end=advance[1]
                    )
                ):
                    return {"status": "skipped", "reason": "checkpoint_moved"}
                await _record_screening(session, document_id, screening, screened_by="ingestion")
                await repo.set_ready(session, document_id, chunk_count=chunk_count)
            elif advance is not None:
                return {"status": "skipped", "reason": f"ingestion_{final.status}"}
        if final.deleted:
            await self._remove_vectors(tenant_id, document_id)
            return {"status": "cancelled"}
        return {
            "status": "ready",
            "chunks": chunk_count,
            "attempts": attempts,
            "trust_level": screening.trust_level,
        }

    async def _read_text(self, key: str, expected_sha256: str) -> str:
        try:
            data = await self.storage.get(key)
        except ObjectNotFoundError:
            raise IngestionError("object_missing", retryable=False) from None
        except Exception as exc:
            log.warning("document_ingest_storage_failed", exc_type=type(exc).__name__)
            raise IngestionError("storage_unavailable", retryable=True) from None
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise IngestionError("content_mismatch", retryable=False)
        try:
            return normalize(data.decode("utf-8"))
        except UnicodeDecodeError:
            raise IngestionError("invalid_content", retryable=False) from None

    async def _index(
        self,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        embedder: Embedder,
        *,
        chunks: list[dict[str, Any]],
    ) -> None:
        if self.vectors is None:
            raise IngestionError("vector_store_not_configured", retryable=False)
        try:
            for start in range(0, len(chunks), INDEX_BATCH):
                batch = chunks[start : start + INDEX_BATCH]
                # CPU-bound (and the first call loads the model): keep it off the event loop.
                vectors = await asyncio.to_thread(embedder.embed, [row["content"] for row in batch])
                await self.vectors.upsert_chunks(
                    tenant_id,
                    embedding_model=embedder.model_id,
                    dim=embedder.dim,
                    chunks=[
                        ChunkVector(
                            chunk_id=row["id"],
                            document_id=document_id,
                            chunk_index=row["chunk_index"],
                            vector=vector,
                        )
                        for row, vector in zip(batch, vectors, strict=True)
                    ],
                )
        except EmbeddingModelUnavailableError:
            # Missing or altered model files: an operator must run the download job.
            log.error("document_ingest_model_unavailable")
            raise IngestionError("embedding_model_unavailable", retryable=False) from None
        except EmbeddingError:
            raise IngestionError("embedding_failed", retryable=False) from None
        except VectorStoreUnavailableError:
            raise IngestionError("vector_store_unavailable", retryable=True) from None
        except VectorStoreError:
            raise IngestionError("vector_store_rejected", retryable=False) from None

    # ------------------------------------------------------------------ re-index (G2.9)

    async def reindex(
        self, tenant_id: uuid.UUID, document_id: uuid.UUID, transaction: Transaction
    ) -> dict[str, Any]:
        """Rebuild a ready document's vectors from its stored chunks (PostgreSQL is canonical).

        * Only a live document whose ingestion is ``ready`` is touched; anything else is skipped,
          so re-indexing can never make a pending, failed, cancelled or deleted document
          searchable. The ingestion record is never changed.
        * The recorded embedding model and size must equal this worker's embedder; a mismatch
          fails instead of mixing vectors of two models.
        * Every stored chunk is checked (count, positions, ids, SHA-256, offsets) before anything
          is written; a corrupt record fails the whole document, it is never skipped.
        * Points are upserted under their chunk ids, so a repeat, a redelivery or a retry after
          a partial upload overwrites the same points: no duplicates, nothing deleted.
        * If the document is deleted meanwhile, the vectors are removed again (the de-index path).
        * Trust (G2.10) is never changed: an existing screening record or review decision stays
          exactly as it is. A document ingested before G2.10 (no record) is screened here from its
          stored chunks and its result recorded, so re-indexing never bypasses screening.
        """
        embedder = self.embedder
        if embedder is None:
            raise IngestionError("embedding_not_configured", retryable=False)
        if self.vectors is None:
            raise IngestionError("vector_store_not_configured", retryable=False)
        async with transaction() as session:
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                return {"status": "not_found"}
            if state.deleted:
                return {"status": "skipped", "reason": "deleted"}
            if state.status != "ready":
                return {"status": "skipped", "reason": f"ingestion_{state.status}"}
            if (
                state.embedding_model is None
                or state.embedding_dim is None
                or state.chunk_count is None
            ):
                raise IngestionError("index_metadata_missing", retryable=False)
            if (state.embedding_model, state.embedding_dim) != (embedder.model_id, embedder.dim):
                raise IngestionError("embedding_model_mismatch", retryable=False)
            rows = await repo.stored_chunks(session, document_id)
            trust_level = await repo.lock_trust(session, document_id)
        _check_integrity(document_id, rows, state.chunk_count)
        screened = False
        if trust_level is None:
            # Legacy document: screen the canonical text rebuilt from the stored chunks.
            screening = await asyncio.to_thread(
                screen_document, canonical_text(rows), [r.content for r in rows]
            )
            async with transaction() as session:
                screened = await _record_screening(
                    session, document_id, screening, screened_by="reindex"
                )
                trust_level = await repo.lock_trust(session, document_id)
        points_before = await self._count(tenant_id, document_id, embedder)
        await self._index(
            tenant_id,
            document_id,
            embedder,
            chunks=[{"id": r.id, "chunk_index": r.chunk_index, "content": r.content} for r in rows],
        )
        async with transaction() as session:
            final = await repo.lock_ingestion(session, document_id)
        if final is None or final.deleted:
            await self._remove_vectors(tenant_id, document_id)
            return {"status": "cancelled", "reason": "deleted_during_reindex"}
        points_after = await self._count(tenant_id, document_id, embedder)
        if points_after != len(rows):
            # Fewer: an upload did not fully land (retry). More: points this document should not
            # have; reported, never deleted here.
            raise IngestionError("vector_count_mismatch", retryable=points_after < len(rows))
        return {
            "status": "reindexed",
            "chunks": len(rows),
            "points_before": points_before,
            "points_after": points_after,
            "trust_level": trust_level,
            "screened": screened,
        }

    async def _count(self, tenant_id: uuid.UUID, document_id: uuid.UUID, embedder: Embedder) -> int:
        assert self.vectors is not None  # noqa: S101 - checked by the caller
        try:
            return await self.vectors.count_document(
                tenant_id, document_id, embedding_model=embedder.model_id, dim=embedder.dim
            )
        except VectorStoreUnavailableError:
            raise IngestionError("vector_store_unavailable", retryable=True) from None
        except VectorStoreError:
            raise IngestionError("vector_store_rejected", retryable=False) from None

    # ------------------------------------------------------------------ failure

    async def mark_failed(
        self, document_id: uuid.UUID, error_code: str, transaction: Transaction
    ) -> bool:
        """Record a final failure (only an attempt still ``processing`` changes)."""
        async with transaction() as session:
            return await repo.set_failed(session, document_id, error_code=error_code)

    # ------------------------------------------------------------------ de-index

    async def deindex(
        self, tenant_id: uuid.UUID, document_id: uuid.UUID, transaction: Transaction
    ) -> dict[str, Any]:
        """Remove a *deleted* document's vectors. A live document is never de-indexed."""
        async with transaction() as session:
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                return {"status": "not_found"}
            if not state.deleted:
                return {"status": "live", "skipped": True}
            if state.status in {"pending", "failed"}:
                await repo.set_cancelled(session, document_id)
        await self._remove_vectors(tenant_id, document_id)
        return {"status": "deindexed"}

    async def _remove_vectors(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
        if self.vectors is None:
            return  # nothing can have been indexed without a vector store
        try:
            await self.vectors.delete_document(tenant_id, document_id)
        except VectorStoreUnavailableError:
            raise IngestionError("vector_store_unavailable", retryable=True) from None
        except VectorStoreError:
            raise IngestionError("vector_store_rejected", retryable=False) from None


async def _record_screening(
    session: AsyncSession,
    document_id: uuid.UUID,
    screening: DocumentScreening,
    *,
    screened_by: str,
) -> bool:
    """Insert the screening result unless the document already has one (never an overwrite).

    A recorded result is also appended to the screening history (G3.5 A3, migration 0017).
    """
    recorded = await repo.insert_trust(
        session,
        document_id,
        trust_level=screening.trust_level,
        screening_version=screening.version,
        screened_by=screened_by,
        instruction_findings=screening.instruction_findings,
        flagged_chunks=screening.flagged_chunks,
        superseded=screening.superseded,
        flagged_chunk_indexes=screening.flagged_chunk_indexes,
    )
    if recorded:
        await repo.insert_history(
            session,
            document_id,
            screening_version=screening.version,
            screened_by=screened_by,
            instruction_findings=screening.instruction_findings,
            flagged_chunks=screening.flagged_chunks,
            superseded=screening.superseded,
            flagged_chunk_indexes=screening.flagged_chunk_indexes,
            trust_before=None,
            trust_after=screening.trust_level,
            review_required_after=False,
        )
    if recorded and screening.flagged:
        # Counts only, never the text that matched.
        log.warning(
            "document_screening_flagged",
            screened_by=screened_by,
            instruction_findings=screening.instruction_findings,
            flagged_chunks=screening.flagged_chunks,
        )
    return recorded


def _screening_of(progress: repo.IngestionProgress) -> DocumentScreening:
    """The screening result recorded with a large document's checkpoint."""
    return DocumentScreening(
        instruction_findings=progress.instruction_findings,
        flagged_chunks=progress.flagged_chunks,
        superseded=progress.superseded,
        version=progress.screening_version,
        flagged_chunk_indexes=tuple(progress.flagged_chunk_indexes or ()),
    )


def _check_range(
    document_id: uuid.UUID, rows: list[repo.StoredChunkRow], start: int, end: int
) -> None:
    """A range read back for indexing must be exactly the chunks ingestion stored."""
    ok = [r.chunk_index for r in rows] == list(range(start, end)) and all(
        r.id == chunk_id(document_id, r.chunk_index)
        and bool(r.content)
        and len(r.content) == r.char_end - r.char_start
        and hashlib.sha256(r.content.encode("utf-8")).hexdigest() == r.content_sha256
        for r in rows
    )
    if not ok:
        log.error("document_range_integrity_failed", start=start, end=end, stored=len(rows))
        raise IngestionError("chunk_integrity_failed", retryable=False)


def canonical_text(rows: list[repo.StoredChunkRow]) -> str:
    """The normalized document text covered by the stored chunks, rebuilt from their offsets.

    Chunks overlap; each contributes only the part after the previous chunk's end. A gap between
    chunks (only trimmed whitespace, possible with zero overlap) is bridged by a line break, so two
    sentences are never fused into one.
    """
    parts: list[str] = []
    end = 0
    for row in rows:
        if row.char_start > end:
            parts.append("\n")
            parts.append(row.content)
        elif row.char_end > end:
            parts.append(row.content[end - row.char_start :])
        end = max(end, row.char_end)
    return "".join(parts)


_canonical_text = canonical_text  # the pre-G3.5 name, kept for existing callers


def _check_integrity(
    document_id: uuid.UUID, rows: list[repo.StoredChunkRow], expected: int
) -> None:
    """Stored chunks must be exactly what ingestion recorded; otherwise fail, never skip.

    Logged details are counts and positions only, never chunk text.
    """
    problem: str | None = None
    if len(rows) != expected:
        problem = "chunk_count"
    elif [r.chunk_index for r in rows] != list(range(expected)):
        problem = "chunk_positions"
    else:
        for r in rows:
            if r.id != chunk_id(document_id, r.chunk_index):
                problem = "chunk_id"
            elif not r.content or len(r.content) != r.char_end - r.char_start:
                problem = "chunk_span"
            elif hashlib.sha256(r.content.encode("utf-8")).hexdigest() != r.content_sha256:
                problem = "chunk_hash"
            if problem:
                break
    if problem:
        log.error(
            "document_reindex_integrity_failed",
            problem=problem,
            expected_chunks=expected,
            stored_chunks=len(rows),
        )
        raise IngestionError("chunk_integrity_failed", retryable=False)
