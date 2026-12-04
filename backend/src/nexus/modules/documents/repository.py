"""Data access for documents, ingestion status, chunks and trust (migrations 0013-0015).

Parameterized SQL only, always inside a session opened with the caller's context (a request's
principal or a tenant task), and every query filters ``tenant_id = nexus_ctx_tenant()`` explicitly
on top of row-level security (ADR-0011). Another tenant's row is therefore never found, so it looks
exactly like a missing one. Normal access also filters ``deleted_at IS NULL``: a soft-deleted
document is not found either.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession

_DOCUMENT_FIELDS = (
    "id", "tenant_id", "filename", "content_type", "size_bytes", "content_sha256", "storage_key",
    "created_by_type", "created_by_user_id", "created_by_api_key_id", "created_at",
)  # fmt: skip
_COLUMNS = ", ".join(_DOCUMENT_FIELDS)
_D_COLUMNS = ", ".join(f"d.{name}" for name in _DOCUMENT_FIELDS)
_I_COLUMNS = (
    "i.status AS ingestion_status, i.attempts AS ingestion_attempts, "
    "i.chunk_count AS ingestion_chunk_count, i.error_code AS ingestion_error_code, "
    "i.updated_at AS ingestion_updated_at"
)
_T_COLUMNS = (
    "t.trust_level AS trust_level, t.screening_version AS trust_screening_version, "
    "t.screened_by AS trust_screened_by, t.instruction_findings AS trust_instruction_findings, "
    "t.flagged_chunks AS trust_flagged_chunks, t.superseded AS trust_superseded, "
    "t.screened_at AS trust_screened_at, t.reviewed_at AS trust_reviewed_at, "
    "t.review_required AS trust_review_required"
)
_LIVE = "d.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL"
_JOIN_INGESTION = (
    "LEFT JOIN document_ingestions i ON i.tenant_id = d.tenant_id AND i.document_id = d.id "
    "LEFT JOIN document_trust t ON t.tenant_id = d.tenant_id AND t.document_id = d.id"
)

_INSERT = text(
    "INSERT INTO documents (id, tenant_id, filename, content_type, size_bytes, content_sha256, "  # noqa: S608 - constant column list
    "storage_key, created_by_type, created_by_user_id, created_by_api_key_id) VALUES "
    "(:id, :tenant_id, :filename, :content_type, :size_bytes, :content_sha256, :storage_key, "
    ":created_by_type, :created_by_user_id, :created_by_api_key_id) "
    f"RETURNING {_COLUMNS}"
)
_INSERT_INGESTION = text(
    "INSERT INTO document_ingestions (document_id, tenant_id) VALUES (:document_id, :tenant_id) "
    "RETURNING status AS ingestion_status, attempts AS ingestion_attempts, "
    "chunk_count AS ingestion_chunk_count, error_code AS ingestion_error_code, "
    "updated_at AS ingestion_updated_at"
)
_GET = text(
    f"SELECT {_D_COLUMNS}, {_I_COLUMNS}, {_T_COLUMNS} FROM documents d {_JOIN_INGESTION} "  # noqa: S608 - constants
    f"WHERE {_LIVE} AND d.id = :id"
)
# Newest first. UUIDv7 ids sort by creation time, so the id is the whole sort key.
_LIST = text(
    f"SELECT {_D_COLUMNS}, {_I_COLUMNS}, {_T_COLUMNS} FROM documents d {_JOIN_INGESTION} "  # noqa: S608 - constants
    f"WHERE {_LIVE} AND (CAST(:after AS uuid) IS NULL OR d.id < CAST(:after AS uuid)) "
    # G2.10 review queue: an optional trust level ("unscreened" = no screening record).
    "AND (CAST(:trust AS text) IS NULL "
    "OR COALESCE(t.trust_level, 'unscreened') = CAST(:trust AS text)) "
    "ORDER BY d.id DESC LIMIT :limit"
)
_SOFT_DELETE = text(
    "UPDATE documents SET deleted_at = now(), deleted_by_type = :by_type, "
    "deleted_by_user_id = :by_user_id, deleted_by_api_key_id = :by_api_key_id "
    "WHERE tenant_id = nexus_ctx_tenant() AND deleted_at IS NULL AND id = :id RETURNING id"
)


@dataclass(frozen=True, slots=True)
class IngestionInfo:
    status: str
    attempts: int
    chunk_count: int | None
    error_code: str | None
    updated_at: datetime


UNSCREENED = "unscreened"  # no screening record: ingested before G2.10, not re-indexed since


@dataclass(frozen=True, slots=True)
class TrustInfo:
    """A document's screening result and review state (G2.10, migration 0015). Counts only."""

    level: str  # clean | flagged | approved | quarantined
    screening_version: str
    screened_by: str
    instruction_findings: int
    flagged_chunks: int
    superseded: bool
    screened_at: datetime
    reviewed_at: datetime | None
    # G3.5 A3: approved, but a newer screening found something the reviewer did not accept.
    review_required: bool = False


@dataclass(frozen=True, slots=True)
class DocumentRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    content_sha256: str
    storage_key: str
    created_by_type: str
    created_by_user_id: uuid.UUID | None
    created_by_api_key_id: uuid.UUID | None
    created_at: datetime
    ingestion: IngestionInfo | None = None
    trust: TrustInfo | None = None

    @property
    def trust_level(self) -> str:
        return self.trust.level if self.trust else UNSCREENED


def _trust(data: dict[str, Any]) -> TrustInfo | None:
    if data.get("trust_level") is None:
        return None
    return TrustInfo(
        level=data["trust_level"],
        screening_version=data["trust_screening_version"],
        screened_by=data["trust_screened_by"],
        instruction_findings=int(data["trust_instruction_findings"]),
        flagged_chunks=int(data["trust_flagged_chunks"]),
        superseded=bool(data["trust_superseded"]),
        screened_at=data["trust_screened_at"],
        reviewed_at=data["trust_reviewed_at"],
        review_required=bool(data.get("trust_review_required")),
    )


def _ingestion(data: dict[str, Any]) -> IngestionInfo | None:
    if data.get("ingestion_status") is None:
        return None  # a document uploaded before migration 0014
    return IngestionInfo(
        status=data["ingestion_status"],
        attempts=int(data["ingestion_attempts"]),
        chunk_count=data["ingestion_chunk_count"],
        error_code=data["ingestion_error_code"],
        updated_at=data["ingestion_updated_at"],
    )


def _row(row: Any) -> DocumentRow:
    data = dict(row)
    document = DocumentRow(**{name: data[name] for name in _DOCUMENT_FIELDS})
    return replace(document, ingestion=_ingestion(data), trust=_trust(data))


async def insert(session: AsyncSession, **values: Any) -> DocumentRow:
    """The document and its pending ingestion, in the caller's transaction."""
    document = _row((await session.execute(_INSERT, values)).mappings().one())
    ingestion = (
        (
            await session.execute(
                _INSERT_INGESTION, {"document_id": document.id, "tenant_id": document.tenant_id}
            )
        )
        .mappings()
        .one()
    )
    return replace(document, ingestion=_ingestion(dict(ingestion)))


async def get(session: AsyncSession, document_id: uuid.UUID) -> DocumentRow | None:
    row = (await session.execute(_GET, {"id": document_id})).mappings().one_or_none()
    return _row(row) if row else None


async def list_page(
    session: AsyncSession, *, after: uuid.UUID | None, limit: int, trust: str | None = None
) -> list[DocumentRow]:
    result = await session.execute(_LIST, {"after": after, "limit": limit, "trust": trust})
    return [_row(row) for row in result.mappings().all()]


async def soft_delete(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    by_type: str,
    by_user_id: uuid.UUID | None,
    by_api_key_id: uuid.UUID | None,
) -> bool:
    """True when a live document of the caller's tenant was marked deleted."""
    result = await session.execute(
        _SOFT_DELETE,
        {
            "id": document_id,
            "by_type": by_type,
            "by_user_id": by_user_id,
            "by_api_key_id": by_api_key_id,
        },
    )
    return result.scalar_one_or_none() is not None


# ---------------------------------------------------------------------------- ingestion

_LOCK_INGESTION = text(
    "SELECT i.status, i.attempts, i.chunk_size, i.chunk_overlap, i.embedding_model, "
    "i.embedding_dim, i.chunk_count, i.updated_at, d.deleted_at IS NOT NULL AS deleted, "
    "d.storage_key, "
    "d.content_sha256 FROM document_ingestions i JOIN documents d "
    "ON d.tenant_id = i.tenant_id AND d.id = i.document_id "
    "WHERE i.tenant_id = nexus_ctx_tenant() AND i.document_id = :id FOR UPDATE OF i"
)
_START_ATTEMPT = text(
    "UPDATE document_ingestions SET status = 'processing', attempts = attempts + 1, "
    "started_at = clock_timestamp(), chunk_size = COALESCE(chunk_size, :chunk_size), "
    "chunk_overlap = COALESCE(chunk_overlap, :chunk_overlap), "
    "embedding_model = COALESCE(embedding_model, :embedding_model), "
    "embedding_dim = COALESCE(embedding_dim, :embedding_dim) "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id "
    "RETURNING attempts, chunk_size, chunk_overlap, embedding_model, embedding_dim"
)
_SET_READY = text(
    "UPDATE document_ingestions SET status = 'ready', chunk_count = :chunk_count, "
    "finished_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND status = 'processing'"
)
_SET_FAILED = text(
    "UPDATE document_ingestions SET status = 'failed', error_code = :error_code, "
    "finished_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND status = 'processing'"
)
_SET_CANCELLED = text(
    "UPDATE document_ingestions SET status = 'cancelled', error_code = NULL, "
    "finished_at = clock_timestamp() WHERE tenant_id = nexus_ctx_tenant() "
    "AND document_id = :id AND status IN ('pending', 'processing', 'failed')"
)
_SET_PENDING = text(
    "UPDATE document_ingestions SET status = 'pending', error_code = NULL "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id "
    "AND status IN ('failed', 'processing')"
)


@dataclass(frozen=True, slots=True)
class IngestionState:
    status: str
    attempts: int
    chunk_size: int | None
    chunk_overlap: int | None
    embedding_model: str | None
    embedding_dim: int | None
    chunk_count: int | None
    updated_at: datetime
    deleted: bool
    storage_key: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class AttemptParameters:
    attempts: int
    chunk_size: int
    chunk_overlap: int
    embedding_model: str
    embedding_dim: int


async def lock_ingestion(session: AsyncSession, document_id: uuid.UUID) -> IngestionState | None:
    """The ingestion row (locked until commit) and its document, deleted or not."""
    row = (await session.execute(_LOCK_INGESTION, {"id": document_id})).mappings().one_or_none()
    return IngestionState(**dict(row)) if row else None


async def start_attempt(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    chunk_size: int,
    chunk_overlap: int,
    embedding_model: str,
    embedding_dim: int,
) -> AttemptParameters:
    """Mark the attempt as processing; parameters already recorded win over the given ones."""
    row = (
        (
            await session.execute(
                _START_ATTEMPT,
                {
                    "id": document_id,
                    "chunk_size": chunk_size,
                    "chunk_overlap": chunk_overlap,
                    "embedding_model": embedding_model,
                    "embedding_dim": embedding_dim,
                },
            )
        )
        .mappings()
        .one()
    )
    return AttemptParameters(**dict(row))


async def set_ready(session: AsyncSession, document_id: uuid.UUID, *, chunk_count: int) -> bool:
    result = await session.execute(_SET_READY, {"id": document_id, "chunk_count": chunk_count})
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def set_failed(session: AsyncSession, document_id: uuid.UUID, *, error_code: str) -> bool:
    result = await session.execute(_SET_FAILED, {"id": document_id, "error_code": error_code})
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def set_cancelled(session: AsyncSession, document_id: uuid.UUID) -> bool:
    result = await session.execute(_SET_CANCELLED, {"id": document_id})
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def set_pending(session: AsyncSession, document_id: uuid.UUID) -> bool:
    result = await session.execute(_SET_PENDING, {"id": document_id})
    return bool(result.rowcount)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------- chunks

_INSERT_CHUNK = text(
    "INSERT INTO document_chunks (id, tenant_id, document_id, chunk_index, char_start, char_end, "
    "content, content_sha256) VALUES (:id, nexus_ctx_tenant(), :document_id, :chunk_index, "
    ":char_start, :char_end, :content, :content_sha256) ON CONFLICT DO NOTHING"
)
_CHUNK_KEYS = text(
    "SELECT id, chunk_index, content_sha256 FROM document_chunks "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id ORDER BY chunk_index"
)
_LOAD_CHUNKS = text(
    "SELECT c.id, c.document_id, c.chunk_index, c.char_start, c.char_end, c.content, d.filename, "
    "COALESCE(t.trust_level, 'unscreened') AS trust_level "
    "FROM document_chunks c "
    "JOIN documents d ON d.tenant_id = c.tenant_id AND d.id = c.document_id "
    "JOIN document_ingestions i ON i.tenant_id = c.tenant_id AND i.document_id = c.document_id "
    "LEFT JOIN document_trust t ON t.tenant_id = c.tenant_id AND t.document_id = c.document_id "
    "WHERE c.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL AND i.status = 'ready' "
    # G2.10: a quarantined document is never retrieved (authoritative here, whatever the vector
    # store returned).
    "AND (t.trust_level IS NULL OR t.trust_level <> 'quarantined') "
    "AND i.embedding_model = :embedding_model AND i.embedding_dim = :embedding_dim "
    "AND c.id = ANY(CAST(:ids AS uuid[]))"
)


@dataclass(frozen=True, slots=True)
class ChunkKey:
    id: uuid.UUID
    chunk_index: int
    content_sha256: str


@dataclass(frozen=True, slots=True)
class StoredChunk:
    id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    char_start: int
    char_end: int
    content: str
    filename: str
    trust_level: str = UNSCREENED


async def insert_chunks(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> None:
    """Idempotent: a chunk that already exists (same document and position) is left as it is."""
    if rows:
        await session.execute(_INSERT_CHUNK, list(rows))


async def chunk_keys(session: AsyncSession, document_id: uuid.UUID) -> list[ChunkKey]:
    result = await session.execute(_CHUNK_KEYS, {"id": document_id})
    return [ChunkKey(**dict(row)) for row in result.mappings().all()]


async def load_chunks(
    session: AsyncSession, ids: Sequence[uuid.UUID], *, embedding_model: str, embedding_dim: int
) -> dict[uuid.UUID, StoredChunk]:
    """Chunks of this tenant's live, fully ingested documents, by id. Others are absent."""
    if not ids:
        return {}
    result = await session.execute(
        _LOAD_CHUNKS,
        {"ids": list(ids), "embedding_model": embedding_model, "embedding_dim": embedding_dim},
    )
    return {row["id"]: StoredChunk(**dict(row)) for row in result.mappings().all()}


# ------------------------------------------------------------ lexical search (migration 0019)

# Full-text search over the same chunks retrieval may return (live, ready, same embedding model,
# not quarantined), in the caller's tenant context. Each query term is weighted by its rarity in
# the workspace (ln(1 + N / chunks containing it)); a chunk's share is the weight of the terms it
# contains divided by the weight of all query terms (a term found nowhere counts in full, so a
# question about something the workspace does not mention never reaches a high share). The
# expression matches the GIN index ix_document_chunks_content_fts. Terms are single lower-case
# alphanumeric words (the caller's tokenizer), bound as an array: never interpolated.
_LEXICAL_SEARCH = text(
    "WITH terms AS (SELECT DISTINCT t FROM unnest(CAST(:terms AS text[])) AS t), "
    "matches AS ("
    "  SELECT terms.t, c.id, c.document_id FROM terms "
    "  JOIN document_chunks c "
    "    ON to_tsvector('simple', c.content) @@ to_tsquery('simple', terms.t) "
    "  JOIN documents d ON d.tenant_id = c.tenant_id AND d.id = c.document_id "
    "  JOIN document_ingestions i ON i.tenant_id = c.tenant_id AND i.document_id = c.document_id "
    "  LEFT JOIN document_trust tr "
    "    ON tr.tenant_id = c.tenant_id AND tr.document_id = c.document_id "
    "  WHERE c.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL AND i.status = 'ready' "
    "    AND (tr.trust_level IS NULL OR tr.trust_level <> 'quarantined') "
    "    AND i.embedding_model = :embedding_model AND i.embedding_dim = :embedding_dim"
    "), "
    "df AS (SELECT t, count(*) AS n FROM matches GROUP BY t), "
    "total AS ("
    "  SELECT GREATEST(COALESCE(sum(i.chunk_count), 0), 1)::float8 AS n FROM documents d "
    "  JOIN document_ingestions i ON i.tenant_id = d.tenant_id AND i.document_id = d.id "
    "  WHERE d.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL AND i.status = 'ready' "
    "    AND i.embedding_model = :embedding_model AND i.embedding_dim = :embedding_dim"
    "), "
    "weights AS ("
    "  SELECT terms.t, ln(1 + total.n / GREATEST(COALESCE(df.n, 0), 1)) AS w "
    "  FROM terms LEFT JOIN df USING (t) CROSS JOIN total"
    "), "
    "scored AS ("
    "  SELECT m.id, m.document_id, sum(w.w) AS score "
    "  FROM matches m JOIN weights w USING (t) GROUP BY m.id, m.document_id"
    ") "
    "SELECT s.id, s.document_id, "
    "       s.score / NULLIF((SELECT sum(w) FROM weights), 0) AS share "
    "FROM scored s "
    "WHERE s.id = ANY(CAST(:have AS uuid[])) "
    "   OR s.id IN (SELECT id FROM scored ORDER BY score DESC, id LIMIT :limit) "
    "ORDER BY share DESC, s.id"
)
_LEXICAL_TERM: Final = re.compile(r"^[a-z0-9]{1,64}$")


@dataclass(frozen=True, slots=True)
class LexicalHit:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    share: float  # 0..1: weight of the query terms this chunk contains / weight of all terms


async def lexical_search(
    session: AsyncSession,
    terms: Sequence[str],
    *,
    limit: int,
    have: Sequence[uuid.UUID] = (),
    embedding_model: str,
    embedding_dim: int,
) -> list[LexicalHit]:
    """The best ``limit`` chunks by term share, plus the share of every chunk in ``have``.

    Best first. Terms that are not plain lower-case words are ignored (they could not have been
    produced by the tokenizer and must never reach ``to_tsquery``).
    """
    words = [t for t in terms if _LEXICAL_TERM.fullmatch(t)]
    if not words:
        return []
    result = await session.execute(
        _LEXICAL_SEARCH,
        {
            "terms": words,
            "have": list(have),
            "limit": limit,
            "embedding_model": embedding_model,
            "embedding_dim": embedding_dim,
        },
    )
    return [
        LexicalHit(row["id"], row["document_id"], float(row["share"] or 0.0))
        for row in result.mappings().all()
    ]


# ---------------------------------------------------------------------------- re-index (G2.9)

_STORED_CHUNKS = text(
    "SELECT id, chunk_index, char_start, char_end, content, content_sha256 FROM document_chunks "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id ORDER BY chunk_index"
)
_READY_DOCUMENTS = text(
    "SELECT d.id, i.chunk_count, i.embedding_model, i.embedding_dim FROM documents d "
    "JOIN document_ingestions i ON i.tenant_id = d.tenant_id AND i.document_id = d.id "
    "WHERE d.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL AND i.status = 'ready' "
    "AND (CAST(:after AS uuid) IS NULL OR d.id > CAST(:after AS uuid)) "
    "ORDER BY d.id LIMIT :limit"
)


@dataclass(frozen=True, slots=True)
class StoredChunkRow:
    id: uuid.UUID
    chunk_index: int
    char_start: int
    char_end: int
    content: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class ReadyDocument:
    id: uuid.UUID
    chunk_count: int | None
    embedding_model: str | None
    embedding_dim: int | None


# Milestone 4 (E-1): what became of documents an answer cited. Stored citations (agent runs,
# conversation messages) keep the metadata they had; this says whether the source is still there.
# A document this tenant cannot see is "unavailable": RLS and the tenant filter hide any other
# tenant's rows, so nothing about them is revealed.
# Milestone 4.1: "purged": deleted and permanently purged (text, bytes and vectors are gone; the
# record shows a placeholder instead of the file name).
CITATION_STATES: Final = ("available", "deleted", "quarantined", "unavailable", "purged")
PURGED_SOURCE_NAME: Final = "Permanently deleted document"
_CITED_DOCUMENTS = text(
    "SELECT d.id, d.deleted_at IS NOT NULL AS deleted, d.purged_at IS NOT NULL AS purged, "
    "COALESCE(t.trust_level, 'unscreened') = 'quarantined' AS quarantined "
    "FROM documents d "
    "LEFT JOIN document_trust t ON t.tenant_id = d.tenant_id AND t.document_id = d.id "
    "WHERE d.tenant_id = nexus_ctx_tenant() AND d.id = ANY(CAST(:ids AS uuid[]))"
)


async def citation_states(session: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[str, str]:
    """``{document id: state}`` for every id given (``CITATION_STATES``)."""
    wanted = sorted({str(i) for i in ids})
    if not wanted:
        return {}
    rows = (await session.execute(_CITED_DOCUMENTS, {"ids": wanted})).all()
    found = {
        str(r.id): "purged"
        if r.purged
        else "deleted"
        if r.deleted
        else "quarantined"
        if r.quarantined
        else "available"
        for r in rows
    }
    return {i: found.get(i, "unavailable") for i in wanted}


def shown_citation(citation: dict[str, Any], state: str) -> dict[str, Any]:
    """A stored citation as shown: a purged source's file name is replaced by a placeholder
    (Milestone 4.1). Stored citations never held document text (ADR-0042)."""
    if state == "purged":
        return {**citation, "filename": PURGED_SOURCE_NAME}
    return citation


def cited_document_ids(citations: Any) -> list[uuid.UUID]:
    """The document ids of stored citation records (malformed entries are skipped)."""
    ids: list[uuid.UUID] = []
    for c in citations if isinstance(citations, list) else []:
        try:
            ids.append(uuid.UUID(str(c["document_id"])))
        except (KeyError, TypeError, ValueError):
            continue
    return ids


async def stored_chunks(session: AsyncSession, document_id: uuid.UUID) -> list[StoredChunkRow]:
    """Every stored chunk of one document of this tenant, in order (the canonical text)."""
    result = await session.execute(_STORED_CHUNKS, {"id": document_id})
    return [StoredChunkRow(**dict(row)) for row in result.mappings().all()]


async def ready_documents(
    session: AsyncSession, *, after: uuid.UUID | None, limit: int
) -> list[ReadyDocument]:
    """Live, fully ingested documents of this tenant, by id (keyset pagination)."""
    result = await session.execute(
        _READY_DOCUMENTS, {"after": str(after) if after else None, "limit": limit}
    )
    return [ReadyDocument(**dict(row)) for row in result.mappings().all()]


# ---------------------------------------------------------------------------- trust (G2.10)

_INSERT_TRUST = text(
    "INSERT INTO document_trust (document_id, tenant_id, trust_level, screening_version, "
    "screened_by, instruction_findings, flagged_chunks, superseded, flagged_chunk_indexes) "
    "VALUES (:document_id, nexus_ctx_tenant(), :trust_level, :screening_version, :screened_by, "
    ":instruction_findings, :flagged_chunks, :superseded, :flagged_chunk_indexes) "
    "ON CONFLICT (document_id) DO NOTHING"
)
_LOCK_TRUST = text(
    "SELECT trust_level FROM document_trust "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id FOR UPDATE"
)
_REVIEW_TRUST = text(
    "UPDATE document_trust SET trust_level = :trust_level, reviewed_by_type = 'user', "
    "reviewed_by_user_id = :user_id, reviewed_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND trust_level = :expected"
)
# The retrieval exclusion list. Bounded: past the cap the PostgreSQL filter in ``load_chunks``
# still excludes every quarantined chunk, results may just be fewer than requested.
MAX_EXCLUDED_DOCUMENTS = 1000
_QUARANTINED = text(
    "SELECT document_id FROM document_trust "
    "WHERE tenant_id = nexus_ctx_tenant() AND trust_level = 'quarantined' "
    "ORDER BY document_id LIMIT :limit"
)


async def insert_trust(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    trust_level: str,
    screening_version: str,
    screened_by: str,
    instruction_findings: int,
    flagged_chunks: int,
    superseded: bool,
    flagged_chunk_indexes: Sequence[int] | None = None,
) -> bool:
    """Record a screening result. An existing record is never overwritten (False then)."""
    result = await session.execute(
        _INSERT_TRUST,
        {
            "document_id": document_id,
            "trust_level": trust_level,
            "screening_version": screening_version,
            "screened_by": screened_by,
            "instruction_findings": instruction_findings,
            "flagged_chunks": flagged_chunks,
            "superseded": superseded,
            "flagged_chunk_indexes": (
                list(flagged_chunk_indexes) if flagged_chunk_indexes is not None else None
            ),
        },
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def lock_trust(session: AsyncSession, document_id: uuid.UUID) -> str | None:
    """The document's trust level (row locked until commit), or None when it was never screened."""
    row = (await session.execute(_LOCK_TRUST, {"id": document_id})).one_or_none()
    return str(row[0]) if row else None


async def review_trust(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    expected: str,
    trust_level: str,
    user_id: uuid.UUID,
) -> bool:
    """Apply a review decision if the level is still ``expected`` (the trigger checks the rest)."""
    result = await session.execute(
        _REVIEW_TRUST,
        {"id": document_id, "expected": expected, "trust_level": trust_level, "user_id": user_id},
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def quarantined_documents(
    session: AsyncSession, *, limit: int = MAX_EXCLUDED_DOCUMENTS
) -> list[uuid.UUID]:
    result = await session.execute(_QUARANTINED, {"limit": limit})
    return [row[0] for row in result.all()]


# ---------------------------------------------------------------------------- progress (G3.5 C)

_INSERT_PROGRESS = text(
    "INSERT INTO document_ingestion_progress (document_id, tenant_id, total_chunks, "
    "screening_version, trust_level, instruction_findings, flagged_chunks, superseded, "
    "flagged_chunk_indexes) VALUES (:document_id, nexus_ctx_tenant(), :total_chunks, "
    ":screening_version, :trust_level, :instruction_findings, :flagged_chunks, :superseded, "
    ":flagged_chunk_indexes) ON CONFLICT (document_id) DO NOTHING"
)
_GET_PROGRESS = text(
    "SELECT total_chunks, indexed_chunks, screening_version, trust_level, instruction_findings, "
    "flagged_chunks, superseded, flagged_chunk_indexes FROM document_ingestion_progress "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id"
)
_ADVANCE_PROGRESS = text(
    "UPDATE document_ingestion_progress SET indexed_chunks = :end "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND indexed_chunks = :start "
    "AND :end > :start"
)
# A processing -> processing update: the guard trigger stamps updated_at, so a long range chain is
# never mistaken for an abandoned attempt (documents.service.STALE_PROCESSING).
_TOUCH_PROCESSING = text(
    "UPDATE document_ingestions SET status = 'processing' "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND status = 'processing'"
)
_CHUNK_RANGE = text(
    "SELECT id, chunk_index, char_start, char_end, content, content_sha256 FROM document_chunks "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id "
    "AND chunk_index >= :start AND chunk_index < :end ORDER BY chunk_index"
)


@dataclass(frozen=True, slots=True)
class IngestionProgress:
    total_chunks: int
    indexed_chunks: int
    screening_version: str
    trust_level: str
    instruction_findings: int
    flagged_chunks: int
    superseded: bool
    flagged_chunk_indexes: list[int] | None = None


async def insert_progress(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    total_chunks: int,
    screening_version: str,
    trust_level: str,
    instruction_findings: int,
    flagged_chunks: int,
    superseded: bool,
    flagged_chunk_indexes: Sequence[int] = (),
) -> bool:
    """Create the document's indexing checkpoint (at zero). An existing one is kept (False)."""
    result = await session.execute(
        _INSERT_PROGRESS,
        {
            "document_id": document_id,
            "total_chunks": total_chunks,
            "screening_version": screening_version,
            "trust_level": trust_level,
            "instruction_findings": instruction_findings,
            "flagged_chunks": flagged_chunks,
            "superseded": superseded,
            "flagged_chunk_indexes": list(flagged_chunk_indexes),
        },
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def get_progress(session: AsyncSession, document_id: uuid.UUID) -> IngestionProgress | None:
    row = (await session.execute(_GET_PROGRESS, {"id": document_id})).mappings().one_or_none()
    return IngestionProgress(**dict(row)) if row else None


async def advance_progress(
    session: AsyncSession, document_id: uuid.UUID, *, start: int, end: int
) -> bool:
    """Compare-and-set: move the checkpoint from ``start`` to ``end`` if it is still ``start``."""
    result = await session.execute(
        _ADVANCE_PROGRESS, {"id": document_id, "start": start, "end": end}
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def touch_processing(session: AsyncSession, document_id: uuid.UUID) -> bool:
    """Mark a processing ingestion as still making progress (refreshes ``updated_at``)."""
    result = await session.execute(_TOUCH_PROCESSING, {"id": document_id})
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def chunk_range(
    session: AsyncSession, document_id: uuid.UUID, *, start: int, end: int
) -> list[StoredChunkRow]:
    """Stored chunks at positions ``start <= index < end``, in order."""
    result = await session.execute(_CHUNK_RANGE, {"id": document_id, "start": start, "end": end})
    return [StoredChunkRow(**dict(row)) for row in result.mappings().all()]


# ---------------------------------------------------------------------------- re-screen (G3.5 A3)

_INSERT_HISTORY = text(
    "INSERT INTO document_screening_history (id, tenant_id, document_id, screening_version, "
    "screened_by, instruction_findings, flagged_chunks, superseded, flagged_chunk_indexes, "
    "trust_before, trust_after, review_required_after) VALUES (:id, nexus_ctx_tenant(), "
    ":document_id, :screening_version, :screened_by, :instruction_findings, :flagged_chunks, "
    ":superseded, :flagged_chunk_indexes, :trust_before, :trust_after, :review_required_after)"
)
_LATEST_HISTORY_VERSION = text(
    "SELECT screening_version FROM document_screening_history "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
# The screening the current level is based on: the basis re-screen record if there is one,
# otherwise the first screening stored on the trust row itself.
_LOCK_TRUST_RECORD = text(
    "SELECT t.trust_level, t.review_required, t.screening_version, "
    "COALESCE(h.instruction_findings, t.instruction_findings) AS instruction_findings, "
    "COALESCE(h.flagged_chunks, t.flagged_chunks) AS flagged_chunks, "
    "CASE WHEN h.id IS NOT NULL THEN h.flagged_chunk_indexes ELSE t.flagged_chunk_indexes END "
    "AS flagged_chunk_indexes "
    "FROM document_trust t LEFT JOIN document_screening_history h "
    "ON h.tenant_id = t.tenant_id AND h.id = t.basis_history_id "
    "WHERE t.tenant_id = nexus_ctx_tenant() AND t.document_id = :id FOR UPDATE OF t"
)
_RESCREEN_TRUST = text(
    "UPDATE document_trust SET trust_level = :trust_level, review_required = :review_required, "
    "basis_history_id = :basis_history_id "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND trust_level = :expected"
)
_ACKNOWLEDGE_TRUST = text(
    "UPDATE document_trust SET trust_level = 'approved', reviewed_by_type = 'user', "
    "reviewed_by_user_id = :user_id, reviewed_at = clock_timestamp() "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id AND trust_level = 'approved' "
    "AND review_required"
)
_RESCREEN_CANDIDATES = text(
    "SELECT d.id FROM documents d "
    "JOIN document_ingestions i ON i.tenant_id = d.tenant_id AND i.document_id = d.id "
    "WHERE d.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL AND i.status = 'ready' "
    "AND (CAST(:after AS uuid) IS NULL OR d.id > CAST(:after AS uuid)) "
    "ORDER BY d.id LIMIT :limit"
)


@dataclass(frozen=True, slots=True)
class TrustRecord:
    """A document's trust row as a re-screen needs it (locked until commit)."""

    trust_level: str
    review_required: bool
    screening_version: str
    instruction_findings: int
    flagged_chunks: int
    flagged_chunk_indexes: list[int] | None


async def insert_history(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    screening_version: str,
    screened_by: str,
    instruction_findings: int,
    flagged_chunks: int,
    superseded: bool,
    flagged_chunk_indexes: Sequence[int],
    trust_before: str | None,
    trust_after: str,
    review_required_after: bool,
) -> uuid.UUID:
    """Append one screening record (append-only; the database refuses any change to it)."""
    history_id = uuid.uuid4()
    await session.execute(
        _INSERT_HISTORY,
        {
            "id": history_id,
            "document_id": document_id,
            "screening_version": screening_version,
            "screened_by": screened_by,
            "instruction_findings": instruction_findings,
            "flagged_chunks": flagged_chunks,
            "superseded": superseded,
            "flagged_chunk_indexes": list(flagged_chunk_indexes),
            "trust_before": trust_before,
            "trust_after": trust_after,
            "review_required_after": review_required_after,
        },
    )
    return history_id


async def latest_history_version(session: AsyncSession, document_id: uuid.UUID) -> str | None:
    row = (await session.execute(_LATEST_HISTORY_VERSION, {"id": document_id})).one_or_none()
    return str(row[0]) if row else None


async def lock_trust_record(session: AsyncSession, document_id: uuid.UUID) -> TrustRecord | None:
    row = (await session.execute(_LOCK_TRUST_RECORD, {"id": document_id})).mappings().one_or_none()
    return TrustRecord(**dict(row)) if row else None


async def rescreen_trust(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    expected: str,
    trust_level: str,
    review_required: bool,
    basis_history_id: uuid.UUID,
) -> bool:
    """Apply a stricter re-screen outcome based on a history record (system context; the guard
    checks the transition and that the record matches it)."""
    result = await session.execute(
        _RESCREEN_TRUST,
        {
            "id": document_id,
            "expected": expected,
            "trust_level": trust_level,
            "review_required": review_required,
            "basis_history_id": basis_history_id,
        },
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def acknowledge_trust(
    session: AsyncSession, document_id: uuid.UUID, *, user_id: uuid.UUID
) -> bool:
    """A reviewer accepts an approved document's newer findings (clears ``review_required``)."""
    result = await session.execute(_ACKNOWLEDGE_TRUST, {"id": document_id, "user_id": user_id})
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def rescreen_candidates(
    session: AsyncSession, *, after: uuid.UUID | None, limit: int
) -> list[uuid.UUID]:
    """Live, ready documents of this tenant after ``after``, by id (keyset pagination)."""
    result = await session.execute(
        _RESCREEN_CANDIDATES, {"after": str(after) if after else None, "limit": limit}
    )
    return [row[0] for row in result.all()]


# ---------------------------------------------------------------------------- judge (G3.5 A1)

_INSERT_JUDGE_VERDICT = text(
    "INSERT INTO document_judge_verdicts (id, tenant_id, document_id, judge_version, "
    "screening_version, model_alias, candidates, judged, injection_votes, errors, latency_ms) "
    "VALUES (:id, nexus_ctx_tenant(), :document_id, :judge_version, :screening_version, "
    ":model_alias, :candidates, :judged, :injection_votes, :errors, :latency_ms)"
)


_JUDGE_STATE = text(
    "SELECT (d.deleted_at IS NULL AND i.status = 'ready') AS ready, EXISTS ("
    "  SELECT 1 FROM document_judge_verdicts v WHERE v.tenant_id = d.tenant_id "
    "  AND v.document_id = d.id AND v.judge_version = :judge_version "
    "  AND v.screening_version = :screening_version) AS judged "
    "FROM documents d "
    "JOIN document_ingestions i ON i.tenant_id = d.tenant_id AND i.document_id = d.id "
    "WHERE d.tenant_id = nexus_ctx_tenant() AND d.id = :id"
)
_JUDGE_VERDICTS = text(
    "SELECT judge_version, screening_version, model_alias, candidates, judged, injection_votes, "
    "errors, latency_ms, created_at FROM document_judge_verdicts "
    "WHERE tenant_id = nexus_ctx_tenant() AND document_id = :id ORDER BY created_at, id"
)


@dataclass(frozen=True, slots=True)
class JudgeState:
    ready: bool  # live and fully ingested
    judged: bool  # a verdict for these judge and screening versions already exists


async def judge_state(
    session: AsyncSession, document_id: uuid.UUID, *, judge_version: str, screening_version: str
) -> JudgeState | None:
    """Whether the document can be judged now and whether it already was (None: not found)."""
    row = (
        await session.execute(
            _JUDGE_STATE,
            {
                "id": document_id,
                "judge_version": judge_version,
                "screening_version": screening_version,
            },
        )
    ).one_or_none()
    return JudgeState(bool(row[0]), bool(row[1])) if row is not None else None


async def judge_verdicts(session: AsyncSession, document_id: uuid.UUID) -> list[dict[str, Any]]:
    """The document's shadow verdicts, oldest first (counts and versions only)."""
    result = await session.execute(_JUDGE_VERDICTS, {"id": document_id})
    return [dict(row) for row in result.mappings().all()]


async def insert_judge_verdict(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    judge_version: str,
    screening_version: str,
    model_alias: str,
    candidates: int,
    judged: int,
    injection_votes: int,
    errors: int,
    latency_ms: int,
) -> None:
    """Record a shadow verdict (append-only, counts only; never read to decide trust)."""
    await session.execute(
        _INSERT_JUDGE_VERDICT,
        {
            "id": uuid.uuid4(),
            "document_id": document_id,
            "judge_version": judge_version,
            "screening_version": screening_version,
            "model_alias": model_alias,
            "candidates": candidates,
            "judged": judged,
            "injection_votes": injection_votes,
            "errors": errors,
            "latency_ms": latency_ms,
        },
    )
