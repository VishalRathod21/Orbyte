"""Document rules: validation, storage, metadata and soft deletion (task G2.1).

Upload order: validate everything first, then write the bytes to object storage, then insert the
metadata row and its audit event in one transaction. If the row can't be written, the stored
object is removed again (best effort) so no unreferenced content is left behind. If storage
fails, nothing is recorded and the caller gets a 503.

The storage key is built only from the tenant id and a server-generated document id. The file
name is display metadata: it never becomes part of a key or a path.

Ingestion (G2.2) is asynchronous. The upload transaction also creates the document's ``pending``
ingestion record; after it commits, the ingestion task is published. Publishing is best effort:
if the broker can't be reached the upload still succeeds, the ingestion stays ``pending`` and
``POST /v1/documents/{id}/ingestion`` publishes it again. Deletion publishes a de-index task the
same way; until it runs, retrieval already ignores the deleted document (it reads PostgreSQL).
"""

from __future__ import annotations

import hashlib
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

from nexus.core.logging import get_logger
from nexus.core.orm import new_uuid7
from nexus.core.pagination import (
    DEFAULT_PAGE_SIZE,
    InvalidCursorError,
    decode_id_cursor,
    encode_cursor,
)
from nexus.core.security.authorization import OWNER_ROLE
from nexus.core.security.principal import Principal
from nexus.core.storage import ObjectStorage, validate_key
from nexus.core.tenancy import TenantDatabase
from nexus.core.vectorstore import TenantVectorStore, VectorStoreError
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.documents import repository as repo
from nexus.modules.documents.errors import (
    DocumentNotFoundError,
    DocumentNotScreenedError,
    DocumentTooLargeError,
    EmptyDocumentError,
    IngestionNotRetryableError,
    InvalidContentError,
    InvalidCursorResponseError,
    InvalidFilenameError,
    OwnerApprovalRequiredError,
    ReindexNotAllowedError,
    StorageUnavailableError,
    TrustTransitionNotAllowedError,
    UnsupportedContentTypeError,
)
from nexus.modules.documents.repository import DocumentRow
from nexus.modules.documents.screening import SCREENING_VERSION

log = get_logger(__name__)

MAX_DOCUMENT_BYTES: Final = 10 * 1024 * 1024
MAX_FILENAME_CHARS: Final = 255
# Content type -> the file extensions accepted for it.
CONTENT_TYPES: Final[dict[str, frozenset[str]]] = {
    "text/plain": frozenset({".txt"}),
    "text/markdown": frozenset({".md", ".markdown"}),
}
_FORBIDDEN_IN_FILENAME: Final = frozenset('/\\<>:"|?*')
# An attempt that has not reported progress for this long is treated as abandoned and may be
# requested again (a worker that died without its message being redelivered).
STALE_PROCESSING: Final = timedelta(minutes=15)


class DocumentDispatcher(Protocol):
    """Publishes the document tasks (wired in ``nexus.main``; absent in unit tests)."""

    async def ingest(self, principal: Principal, document_id: uuid.UUID) -> None: ...

    async def deindex(self, principal: Principal, document_id: uuid.UUID) -> None: ...

    async def reindex(self, principal: Principal, document_id: uuid.UUID) -> None: ...

    async def rescreen(self, principal: Principal) -> None: ...


# G2.10 review decisions -> (target level, levels the decision may be applied to). Mirrors the
# trigger in migration 0015, which enforces it for every role: nothing ever moves to clean or
# flagged, and an approval is always a recorded human decision.
TRUST_DECISIONS: Final[dict[str, tuple[str, frozenset[str]]]] = {
    "approve": ("approved", frozenset({"flagged", "quarantined"})),
    "quarantine": ("quarantined", frozenset({"clean", "flagged", "approved"})),
    # G3.5 A3: accept the newer findings of an approved document marked for re-review.
    "acknowledge": ("approved", frozenset({"approved"})),
}
# Trust matrix T18: (current level, target level) that only an owner may decide. The guard function
# of migration 0018 enforces the same pair for every database session.
OWNER_ONLY_TRANSITION: Final = ("quarantined", "approved")

# Bulk re-index requests list at most this many ready documents per call (keyset pagination).
MAX_BULK_REINDEX: Final = 500
IndexState = str  # "complete" | "partial" | "missing" | "excess" | "not_indexed" | "unavailable"


@dataclass(frozen=True, slots=True)
class IndexStatus:
    """Counts only: how many stored chunks a document has and how many vectors are indexed."""

    document_id: uuid.UUID
    ingestion_status: str | None
    chunk_count: int | None
    indexed_points: int | None
    state: IndexState
    embedding_model: str | None


@dataclass(frozen=True, slots=True)
class BulkReindex:
    considered: int
    queued: int
    already_complete: int
    unknown: int  # the index could not be read; queued anyway (re-indexing is idempotent)
    publish_failed: int
    next_after: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class DocumentPage:
    items: list[DocumentRow]
    next_cursor: str | None


def storage_key(tenant_id: uuid.UUID, document_id: uuid.UUID) -> str:
    """The only place a document's object key is built. No client input reaches it."""
    return validate_key(f"tenants/{tenant_id}/documents/{document_id}/original")


def parse_content_type(header: str | None) -> str:
    """``text/plain`` or ``text/markdown``, optionally with ``charset=utf-8``. Nothing else."""
    if not header:
        raise UnsupportedContentTypeError()
    media_type, *params = (part.strip() for part in header.split(";"))
    media_type = media_type.lower()
    if media_type not in CONTENT_TYPES:
        raise UnsupportedContentTypeError()
    for param in params:
        name, _, value = param.partition("=")
        if name.strip().lower() != "charset":
            raise UnsupportedContentTypeError()
        if value.strip().strip('"').lower() not in {"utf-8", "utf8"}:
            raise UnsupportedContentTypeError()
    return media_type


def validate_filename(filename: str, content_type: str) -> str:
    """A display name, never a path. Returns the NFC-normalized name."""
    name = unicodedata.normalize("NFC", filename)
    if (
        not 1 <= len(name) <= MAX_FILENAME_CHARS
        or name != name.strip()
        or name in {".", ".."}
        or name.startswith(".")
        or any(ch in _FORBIDDEN_IN_FILENAME for ch in name)
        # Cc control, Cf format (bidi overrides, zero-width), Cs surrogates, Co/Cn unassigned.
        or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn"} for ch in name)
        or any(unicodedata.category(ch).startswith("Z") and ch != " " for ch in name)
    ):
        raise InvalidFilenameError()
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or f".{extension.lower()}" not in CONTENT_TYPES[content_type]:
        raise InvalidFilenameError("The file extension does not match the content type")
    return name


def validate_content(data: bytes) -> None:
    """Text only: valid UTF-8 without NUL bytes, and not empty or whitespace-only."""
    if len(data) > MAX_DOCUMENT_BYTES:
        raise DocumentTooLargeError()
    if not data:
        raise EmptyDocumentError()
    if b"\x00" in data:
        raise InvalidContentError()
    try:
        decoded = data.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidContentError() from None
    if not decoded.strip():
        raise EmptyDocumentError()


class DocumentService:
    def __init__(
        self,
        db: TenantDatabase,
        storage: ObjectStorage,
        audit: AuditService,
        *,
        dispatcher: DocumentDispatcher | None = None,
        vectors: TenantVectorStore | None = None,
    ) -> None:
        self.db = db
        self.storage = storage
        self.audit = audit
        self.dispatcher = dispatcher
        # Read-only in the API: used only to count indexed points for index status (G2.9).
        self.vectors = vectors

    async def _publish(self, kind: str, principal: Principal, document_id: uuid.UUID) -> bool:
        """Best effort, after commit: a broker failure is logged, never raised to the client."""
        if self.dispatcher is None:
            return False
        try:
            if kind == "ingest":
                await self.dispatcher.ingest(principal, document_id)
            elif kind == "reindex":
                await self.dispatcher.reindex(principal, document_id)
            else:
                await self.dispatcher.deindex(principal, document_id)
        except Exception as exc:
            log.error("document_task_publish_failed", task=kind, exc_type=type(exc).__name__)
            return False
        return True

    @staticmethod
    def _event(
        principal: Principal, action: str, document_id: uuid.UUID, **details: object
    ) -> AuditEvent:
        return AuditEvent(
            action,
            "success",
            principal.actor_type.value,
            actor_id=principal.actor_id,
            session_id=principal.session_id,
            resource_type="document",
            resource_id=str(document_id),
            details=details,
        )

    async def upload(
        self,
        principal: Principal,
        *,
        filename: str,
        content_type_header: str | None,
        data: bytes,
        meta: RequestMeta,
    ) -> DocumentRow:
        content_type = parse_content_type(content_type_header)
        name = validate_filename(filename, content_type)
        validate_content(data)
        document_id = new_uuid7()
        key = storage_key(principal.tenant_id, document_id)
        digest = hashlib.sha256(data).hexdigest()
        try:
            await self.storage.put(key, data, content_type=f"{content_type}; charset=utf-8")
        except Exception as exc:
            # Type only: storage errors can carry endpoints, bucket names or keys.
            log.error("document_storage_put_failed", exc_type=type(exc).__name__)
            raise StorageUnavailableError() from None
        is_key = principal.is_api_key
        try:
            async with self.db.scoped(principal.tenant_context()) as session:
                row = await repo.insert(
                    session,
                    id=document_id,
                    tenant_id=principal.tenant_id,
                    filename=name,
                    content_type=content_type,
                    size_bytes=len(data),
                    content_sha256=digest,
                    storage_key=key,
                    created_by_type="api_key" if is_key else "user",
                    created_by_user_id=None if is_key else principal.user_id,
                    created_by_api_key_id=principal.api_key_id if is_key else None,
                )
                await self.audit.record(
                    session,
                    tenant_id=principal.tenant_id,
                    meta=meta,
                    # Size and type only: a file name can itself be sensitive.
                    event=self._event(
                        principal,
                        "document.uploaded",
                        document_id,
                        content_type=content_type,
                        size_bytes=len(data),
                    ),
                )
        except BaseException:
            await self._remove_orphan(key)
            raise
        await self._publish("ingest", principal, document_id)
        return row

    async def _remove_orphan(self, key: str) -> None:
        """The metadata row was not written: take the stored bytes back out (best effort)."""
        try:
            await self.storage.delete(key)
        except Exception as exc:
            log.error("document_orphan_cleanup_failed", exc_type=type(exc).__name__)

    async def get(self, principal: Principal, document_id: uuid.UUID) -> DocumentRow:
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get(session, document_id)
        if row is None:
            raise DocumentNotFoundError()
        return row

    async def list(
        self,
        principal: Principal,
        *,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
        trust: str | None = None,
    ) -> DocumentPage:
        after: uuid.UUID | None = None
        if cursor is not None:
            try:
                after = decode_id_cursor(cursor)
            except InvalidCursorError:
                raise InvalidCursorResponseError() from None
        async with self.db.scoped(principal.tenant_context()) as session:
            rows = await repo.list_page(session, after=after, limit=limit + 1, trust=trust)
        if len(rows) <= limit:
            return DocumentPage(rows, None)
        items = rows[:limit]
        return DocumentPage(items, encode_cursor(str(items[-1].id)))

    async def delete(
        self, principal: Principal, document_id: uuid.UUID, *, meta: RequestMeta
    ) -> None:
        """Soft delete. The row and the stored object are kept; normal access no longer finds
        the document. Deleting a missing, foreign or already-deleted document is a 404."""
        is_key = principal.is_api_key
        async with self.db.scoped(principal.tenant_context()) as session:
            deleted = await repo.soft_delete(
                session,
                document_id,
                by_type="api_key" if is_key else "user",
                by_user_id=None if is_key else principal.user_id,
                by_api_key_id=principal.api_key_id if is_key else None,
            )
            if not deleted:
                raise DocumentNotFoundError()
            await self.audit.record(
                session,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=self._event(principal, "document.deleted", document_id),
            )
        await self._publish("deindex", principal, document_id)

    async def request_ingestion(
        self, principal: Principal, document_id: uuid.UUID, *, meta: RequestMeta
    ) -> DocumentRow:
        """Publish the ingestion task again for a ``pending``, ``failed`` or abandoned document.

        A ``failed`` or abandoned (stale ``processing``) ingestion goes back to ``pending``. A
        ``processing``, ``ready`` or ``cancelled`` one can't be requested again (409).
        """
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get(session, document_id)
            if row is None:
                raise DocumentNotFoundError()
            state = await repo.lock_ingestion(session, document_id)
            if state is None:
                raise IngestionNotRetryableError()
            if state.status == "pending":
                pass  # never published, or published and not yet picked up: publish again
            elif state.status == "failed" or (
                state.status == "processing"
                and state.updated_at < datetime.now(UTC) - STALE_PROCESSING
            ):
                await repo.set_pending(session, document_id)
            else:
                raise IngestionNotRetryableError()
            await self.audit.record(
                session,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=self._event(
                    principal, "document.ingestion_requested", document_id, previous=state.status
                ),
            )
            refreshed = await repo.get(session, document_id)
        await self._publish("ingest", principal, document_id)
        return refreshed or row

    # ------------------------------------------------------------------ trust review (G2.10)

    async def review_trust(
        self, principal: Principal, document_id: uuid.UUID, *, decision: str, meta: RequestMeta
    ) -> DocumentRow:
        """Approve or quarantine one screened document of the caller's workspace.

        Reviewers are users holding ``tenant:update`` (checked by the route; API keys can never
        hold it). Missing, foreign or deleted documents are 404; a document without a screening
        record is 409 ``document_not_screened``; a decision the state machine does not allow
        (e.g. approving a clean or already approved document) is 409. Audited with both levels.

        Approving a **quarantined** document needs an owner (trust matrix T18): anyone else gets
        403 ``owner_approval_required``, nothing changes, and the refusal is audited as
        ``document.trust_change_denied``. Migration 0018 enforces the same rule in the database.
        """
        try:
            return await self._review_trust(principal, document_id, decision=decision, meta=meta)
        except OwnerApprovalRequiredError:
            # The review transaction has rolled back; the refusal is recorded on its own.
            await self.audit.record_independent(
                principal.tenant_context(),
                AuditEvent(
                    "document.trust_change_denied",
                    "denied",
                    principal.actor_type.value,
                    actor_id=principal.actor_id,
                    session_id=principal.session_id,
                    resource_type="document",
                    resource_id=str(document_id),
                    details={
                        "previous": "quarantined",
                        "requested": "approved",
                        "decision": decision,
                        "reason": "owner_required",
                    },
                ),
                meta,
            )
            log.warning("document_trust_change_denied", reason="owner_required")
            raise

    async def _review_trust(
        self, principal: Principal, document_id: uuid.UUID, *, decision: str, meta: RequestMeta
    ) -> DocumentRow:
        target, allowed_from = TRUST_DECISIONS[decision]
        user_id = principal.user_id
        if user_id is None:  # defence in depth: the route admits user sessions only
            raise TrustTransitionNotAllowedError()
        async with self.db.scoped(principal.tenant_context()) as session:
            if await repo.get(session, document_id) is None:
                raise DocumentNotFoundError()
            current = await repo.lock_trust(session, document_id)
            if current is None:
                raise DocumentNotScreenedError()
            if current not in allowed_from:
                raise TrustTransitionNotAllowedError()
            if (current, target) == OWNER_ONLY_TRANSITION and principal.role != OWNER_ROLE:
                raise OwnerApprovalRequiredError()
            if decision == "acknowledge":
                # Only an approved document marked for re-review (G3.5 A3); otherwise 409.
                changed = await repo.acknowledge_trust(session, document_id, user_id=user_id)
            else:
                changed = await repo.review_trust(
                    session, document_id, expected=current, trust_level=target, user_id=user_id
                )
            if not changed:
                raise TrustTransitionNotAllowedError()
            await self.audit.record(
                session,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=self._event(
                    principal,
                    "document.trust_changed",
                    document_id,
                    previous=current,
                    new=target,
                    decision=decision,
                ),
            )
            row = await repo.get(session, document_id)
        assert row is not None  # noqa: S101 - locked and live within this transaction
        log.info("document_trust_changed", previous=current, new=target)
        return row

    # ------------------------------------------------------------------ re-screen (G3.5 A3)

    async def request_rescreen(self, principal: Principal, *, meta: RequestMeta) -> bool:
        """Queue a re-screen of every ready document of the caller's workspace (owners/admins).

        One task walks the workspace in pages (ADR-0039); documents already screened by the
        current rules are skipped, so repeating the request is harmless. Audited; returns whether
        the task was published (False only when the broker refused it).
        """
        queued = False
        if self.dispatcher is not None:
            try:
                await self.dispatcher.rescreen(principal)
                queued = True
            except Exception as exc:
                log.error(
                    "document_task_publish_failed", task="rescreen", exc_type=type(exc).__name__
                )
        await self.audit.record_independent(
            principal.tenant_context(),
            AuditEvent(
                "documents.rescreen_requested",
                "success" if queued else "failure",
                principal.actor_type.value,
                actor_id=principal.actor_id,
                session_id=principal.session_id,
                resource_type="document",
                details={"screening_version": SCREENING_VERSION, "queued": queued},
            ),
            meta,
        )
        return queued

    # ------------------------------------------------------------------ re-index (G2.9)

    async def request_reindex(
        self, principal: Principal, document_id: uuid.UUID, *, meta: RequestMeta
    ) -> bool:
        """Publish a re-index of one ready document of the caller's workspace.

        Missing, foreign or deleted documents are 404; any ingestion other than ``ready`` is 409.
        Returns whether the task was published (False only when the broker refused it).
        """
        async with self.db.scoped(principal.tenant_context()) as session:
            if await repo.get(session, document_id) is None:
                raise DocumentNotFoundError()
            state = await repo.lock_ingestion(session, document_id)
            if state is None or state.status != "ready":
                raise ReindexNotAllowedError()
            await self.audit.record(
                session,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=self._event(principal, "document.reindex_requested", document_id),
            )
        return await self._publish("reindex", principal, document_id)

    async def index_status(self, principal: Principal, document_id: uuid.UUID) -> IndexStatus:
        """Stored chunks vs indexed vectors for one document (read-only; counts only)."""
        async with self.db.scoped(principal.tenant_context()) as session:
            if await repo.get(session, document_id) is None:
                raise DocumentNotFoundError()
            state = await repo.lock_ingestion(session, document_id)
        if state is None or state.status != "ready":
            return IndexStatus(
                document_id, state.status if state else None, None, None, "not_indexed", None
            )
        points = await self._count_points(principal, document_id, state)
        return IndexStatus(
            document_id,
            state.status,
            state.chunk_count,
            points,
            _index_state(state.chunk_count, points),
            state.embedding_model,
        )

    async def request_tenant_reindex(
        self,
        principal: Principal,
        *,
        meta: RequestMeta,
        only_incomplete: bool,
        after: uuid.UUID | None,
        limit: int,
    ) -> BulkReindex:
        """Re-index the caller's workspace: one task per ready document, at most ``limit``.

        Tenant-scoped by construction: documents are listed under the caller's row-level
        security, inside this request, so no system-wide privilege is involved. With
        ``only_incomplete``, documents whose vectors are all present are skipped.
        """
        if not 1 <= limit <= MAX_BULK_REINDEX:
            raise ValueError(f"limit must be between 1 and {MAX_BULK_REINDEX}")
        async with self.db.scoped(principal.tenant_context()) as session:
            documents = await repo.ready_documents(session, after=after, limit=limit)
        queued = complete = unknown = failed = 0
        for doc in documents:
            if only_incomplete:
                points = await self._count_points(principal, doc.id, doc)
                state = _index_state(doc.chunk_count, points)
                if state == "complete":
                    complete += 1
                    continue
                if state == "unavailable":
                    unknown += 1
            if await self._publish("reindex", principal, doc.id):
                queued += 1
            else:
                failed += 1
        result = BulkReindex(
            considered=len(documents),
            queued=queued,
            already_complete=complete,
            unknown=unknown,
            publish_failed=failed,
            next_after=documents[-1].id if len(documents) == limit else None,
        )
        await self.audit.record_independent(
            principal.tenant_context(),
            AuditEvent(
                "documents.reindex_requested",
                "success",
                principal.actor_type.value,
                actor_id=principal.actor_id,
                session_id=principal.session_id,
                resource_type="document",
                details={"considered": result.considered, "queued": result.queued,
                         "already_complete": result.already_complete,
                         "only_incomplete": only_incomplete},
            ),
            meta,
        )  # fmt: skip
        return result

    async def _count_points(
        self, principal: Principal, document_id: uuid.UUID, record: object
    ) -> int | None:
        model = getattr(record, "embedding_model", None)
        dim = getattr(record, "embedding_dim", None)
        if self.vectors is None or model is None or dim is None:
            return None
        try:
            return await self.vectors.count_document(
                principal.tenant_id, document_id, embedding_model=model, dim=dim
            )
        except VectorStoreError as exc:
            log.warning("document_index_count_failed", exc_type=type(exc).__name__)
            return None


def _index_state(chunk_count: int | None, points: int | None) -> IndexState:
    if points is None or chunk_count is None:
        return "unavailable"
    if points == chunk_count:
        return "complete"
    if points == 0:
        return "missing"
    return "partial" if points < chunk_count else "excess"
