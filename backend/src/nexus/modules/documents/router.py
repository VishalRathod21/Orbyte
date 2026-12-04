"""Document endpoints (task G2.1). Session or API key; ``documents:read`` / ``documents:write``.

``POST /v1/documents?filename=notes.md`` takes the file itself as the request body, with
``Content-Type: text/plain`` or ``text/markdown``. There is no multipart form. The body is read
in pieces and abandoned as soon as it passes 10 MiB, after authentication and authorization have
already succeeded.

Another tenant's document id answers 404, exactly like an id that does not exist.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from nexus.core.pagination import DEFAULT_PAGE_SIZE, MAX_CURSOR_LENGTH, MAX_PAGE_SIZE
from nexus.core.security.principal import Principal
from nexus.modules.documents.errors import DocumentError, DocumentTooLargeError
from nexus.modules.documents.repository import DocumentRow
from nexus.modules.documents.screening import SCREENING_VERSION
from nexus.modules.documents.service import (
    MAX_BULK_REINDEX,
    MAX_DOCUMENT_BYTES,
    DocumentService,
)
from nexus.modules.identity.deps import MetaDep, require

router = APIRouter(prefix="/v1/documents", tags=["documents"])


class IngestionOut(BaseModel):
    status: Literal["pending", "processing", "ready", "failed", "cancelled"]
    attempts: int
    chunk_count: int | None
    error_code: str | None
    updated_at: datetime


TrustLevel = Literal["clean", "flagged", "approved", "quarantined"]


class TrustOut(BaseModel):
    """Ingestion-time screening result and review state (G2.10). Counts only, never text."""

    level: TrustLevel
    screening_version: str
    screened_by: Literal["ingestion", "reindex", "rescreen"]
    instruction_findings: int
    flagged_chunks: int
    superseded: bool
    screened_at: datetime
    reviewed_at: datetime | None
    # G3.5 A3 (additive): approved, but a newer screening found something the reviewer has not
    # accepted yet. Retrieval is unchanged; acknowledge or quarantine to settle it.
    review_required: bool = False


class DocumentOut(BaseModel):
    id: uuid.UUID
    filename: str
    content_type: Literal["text/plain", "text/markdown"]
    size_bytes: int
    content_sha256: str
    created_by_type: Literal["user", "api_key"]
    created_by: uuid.UUID
    created_at: datetime
    ingestion: IngestionOut | None
    # None: not screened yet (still ingesting, or ingested before G2.10 and not re-indexed).
    trust: TrustOut | None = None


class DocumentPageOut(BaseModel):
    items: list[DocumentOut]
    next_cursor: str | None


def _out(row: DocumentRow) -> DocumentOut:
    creator = row.created_by_user_id or row.created_by_api_key_id
    assert creator is not None  # noqa: S101 - guaranteed by ck_documents_creator
    return DocumentOut(
        id=row.id,
        filename=row.filename,
        content_type=row.content_type,  # constrained by the table's CHECK
        size_bytes=row.size_bytes,
        content_sha256=row.content_sha256,
        created_by_type=row.created_by_type,
        created_by=creator,
        created_at=row.created_at,
        ingestion=(
            IngestionOut(
                status=row.ingestion.status,  # constrained by the table's CHECK
                attempts=row.ingestion.attempts,
                chunk_count=row.ingestion.chunk_count,
                error_code=row.ingestion.error_code,
                updated_at=row.ingestion.updated_at,
            )
            if row.ingestion is not None
            else None
        ),
        trust=(
            TrustOut(
                level=row.trust.level,  # constrained by the table's CHECK
                screening_version=row.trust.screening_version,
                screened_by=row.trust.screened_by,
                instruction_findings=row.trust.instruction_findings,
                flagged_chunks=row.trust.flagged_chunks,
                superseded=row.trust.superseded,
                screened_at=row.trust.screened_at,
                reviewed_at=row.trust.reviewed_at,
                review_required=row.trust.review_required,
            )
            if row.trust is not None
            else None
        ),
    )


def get_documents(request: Request) -> DocumentService:
    service: DocumentService = request.app.state.documents
    return service


DocumentsDep = Annotated[DocumentService, Depends(get_documents)]
Reader = Annotated[Principal, Depends(require("documents:read", allow_api_key=True))]
Writer = Annotated[Principal, Depends(require("documents:write", allow_api_key=True))]
# Workspace-wide re-index (G2.9) and trust review (G2.10): owners and admins, user sessions only
# (API keys can never hold tenant:update), so a leaked key cannot trigger a full re-embedding of a
# workspace or change what retrieval may use.
WorkspaceAdmin = Annotated[Principal, Depends(require("tenant:update"))]


class TrustReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "quarantine", "acknowledge"]


class ReindexOut(BaseModel):
    document_id: uuid.UUID
    queued: bool  # False only if the task broker refused the message (try again)


class IndexStatusOut(BaseModel):
    document_id: uuid.UUID
    ingestion_status: str | None
    chunk_count: int | None
    indexed_points: int | None
    # complete | partial | missing | excess | not_indexed | unavailable
    state: str
    embedding_model: str | None


class RescreenOut(BaseModel):
    queued: bool  # False only if the task broker refused the message (try again)
    screening_version: str


class BulkReindexIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    only_incomplete: bool = True
    after: uuid.UUID | None = None  # keyset cursor: next_after of the previous response
    limit: int = Field(default=200, ge=1, le=MAX_BULK_REINDEX)


class BulkReindexOut(BaseModel):
    considered: int
    queued: int
    already_complete: int
    unknown: int
    publish_failed: int
    next_after: uuid.UUID | None


Filename = Annotated[str, Query(min_length=1, max_length=1024)]
Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
Cursor = Annotated[str | None, Query(min_length=1, max_length=MAX_CURSOR_LENGTH)]
TrustFilter = Annotated[
    Literal["clean", "flagged", "approved", "quarantined", "unscreened"] | None, Query()
]


async def _read_body(request: Request) -> bytes:
    """The whole body, or DocumentTooLargeError as soon as it exceeds the limit."""
    declared = request.headers.get("content-length")
    if (
        declared is not None
        and declared.isascii()
        and declared.isdigit()
        and int(declared) > MAX_DOCUMENT_BYTES
    ):
        raise DocumentTooLargeError()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_DOCUMENT_BYTES:  # a missing or understated Content-Length changes nothing
            raise DocumentTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("", response_model=DocumentOut, status_code=status.HTTP_201_CREATED)
async def upload_document(
    request: Request,
    filename: Filename,
    principal: Writer,
    documents: DocumentsDep,
    meta: MetaDep,
) -> DocumentOut:
    row = await documents.upload(
        principal,
        filename=filename,
        content_type_header=request.headers.get("content-type"),
        data=await _read_body(request),
        meta=meta,
    )
    return _out(row)


@router.get("", response_model=DocumentPageOut)
async def list_documents(
    principal: Reader,
    documents: DocumentsDep,
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: Cursor = None,
    trust: TrustFilter = None,
) -> DocumentPageOut:
    """Newest first. ``trust`` narrows the list to one trust level (the G2.10 review queue)."""
    page = await documents.list(principal, limit=limit, cursor=cursor, trust=trust)
    return DocumentPageOut(items=[_out(row) for row in page.items], next_cursor=page.next_cursor)


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: uuid.UUID, principal: Reader, documents: DocumentsDep
) -> DocumentOut:
    return _out(await documents.get(principal, document_id))


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID, principal: Writer, documents: DocumentsDep, meta: MetaDep
) -> Response:
    await documents.delete(principal, document_id, meta=meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{document_id}/ingestion", response_model=DocumentOut, status_code=status.HTTP_202_ACCEPTED
)
async def request_ingestion(
    document_id: uuid.UUID, principal: Writer, documents: DocumentsDep, meta: MetaDep
) -> DocumentOut:
    """Publish the ingestion again for a pending, failed or abandoned document (409 otherwise)."""
    return _out(await documents.request_ingestion(principal, document_id, meta=meta))


@router.post("/{document_id}/trust", response_model=DocumentOut)
async def review_trust(
    document_id: uuid.UUID,
    body: TrustReviewIn,
    principal: WorkspaceAdmin,
    documents: DocumentsDep,
    meta: MetaDep,
) -> DocumentOut:
    """Approve a flagged (or quarantined) document, or quarantine one (owners/admins; G2.10).

    ``acknowledge`` (G3.5 A3) accepts the newer findings of an approved document marked
    ``review_required``; it is 409 for any other document.

    A quarantined document is excluded from retrieval and answers until it is approved. Approving
    a quarantined document needs an owner: anyone else gets 403 ``owner_approval_required``.
    """
    return _out(
        await documents.review_trust(principal, document_id, decision=body.decision, meta=meta)
    )


@router.post("/rescreen", response_model=RescreenOut, status_code=status.HTTP_202_ACCEPTED)
async def rescreen_workspace(
    principal: WorkspaceAdmin, documents: DocumentsDep, meta: MetaDep
) -> RescreenOut:
    """Screen every ready document again with the current rules (owners/admins; G3.5 A3).

    Trust only ever becomes stricter: a clean document may become flagged and an approved one may
    be marked ``review_required``; nothing is cleared or approved. Documents already screened by
    the current rules are skipped, so repeating the request is harmless.
    """
    queued = await documents.request_rescreen(principal, meta=meta)
    return RescreenOut(queued=queued, screening_version=SCREENING_VERSION)


@router.post("/reindex", response_model=BulkReindexOut, status_code=status.HTTP_202_ACCEPTED)
async def reindex_workspace(
    body: BulkReindexIn, principal: WorkspaceAdmin, documents: DocumentsDep, meta: MetaDep
) -> BulkReindexOut:
    """Queue a re-index for the workspace's ready documents (owners/admins; G2.9)."""
    result = await documents.request_tenant_reindex(
        principal, meta=meta, only_incomplete=body.only_incomplete, after=body.after,
        limit=body.limit,
    )  # fmt: skip
    return BulkReindexOut(
        considered=result.considered, queued=result.queued,
        already_complete=result.already_complete, unknown=result.unknown,
        publish_failed=result.publish_failed, next_after=result.next_after,
    )  # fmt: skip


@router.post(
    "/{document_id}/reindex", response_model=ReindexOut, status_code=status.HTTP_202_ACCEPTED
)
async def reindex_document(
    document_id: uuid.UUID, principal: Writer, documents: DocumentsDep, meta: MetaDep
) -> ReindexOut:
    """Rebuild one ready document's vectors from its stored chunks (409 if not ready; G2.9)."""
    queued = await documents.request_reindex(principal, document_id, meta=meta)
    return ReindexOut(document_id=document_id, queued=queued)


@router.get("/{document_id}/index-status", response_model=IndexStatusOut)
async def index_status(
    document_id: uuid.UUID, principal: Reader, documents: DocumentsDep
) -> IndexStatusOut:
    """Stored chunks vs indexed vectors: counts only, never content (G2.9)."""
    s = await documents.index_status(principal, document_id)
    return IndexStatusOut(
        document_id=s.document_id, ingestion_status=s.ingestion_status, chunk_count=s.chunk_count,
        indexed_points=s.indexed_points, state=s.state, embedding_model=s.embedding_model,
    )  # fmt: skip


async def _document_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, DocumentError) else DocumentError()
    body = {
        "type": "about:blank",
        "title": err.title,
        "status": err.status,
        "detail": err.message,
        "code": err.code,
    }
    return JSONResponse(body, status_code=err.status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(DocumentError, _document_error)
