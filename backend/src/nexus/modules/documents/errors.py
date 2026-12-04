"""Document errors mapped to RFC 9457 responses. ``code`` is the stable, machine-readable part.

Details are fixed strings: file names, content and storage internals are never echoed.
"""

from __future__ import annotations

from typing import ClassVar


class DocumentError(Exception):
    status: ClassVar[int] = 400
    title: ClassVar[str] = "Bad Request"
    code: ClassVar[str] = "invalid_document"
    detail: ClassVar[str] = "The document could not be processed"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(self.code)
        self.message = detail or self.detail


class InvalidFilenameError(DocumentError):
    status, title, code = 422, "Unprocessable Content", "invalid_filename"
    detail = "The file name is not allowed"


class UnsupportedContentTypeError(DocumentError):
    status, title, code = 415, "Unsupported Media Type", "unsupported_content_type"
    detail = "Only text/plain and text/markdown documents in UTF-8 are accepted"


class EmptyDocumentError(DocumentError):
    status, title, code = 422, "Unprocessable Content", "empty_document"
    detail = "The document is empty"


class InvalidContentError(DocumentError):
    status, title, code = 422, "Unprocessable Content", "invalid_content"
    detail = "The document is not valid UTF-8 text"


class DocumentTooLargeError(DocumentError):
    status, title, code = 413, "Content Too Large", "document_too_large"
    detail = "The document exceeds the maximum size of 10 MiB"


class InvalidCursorResponseError(DocumentError):
    status, title, code = 422, "Unprocessable Content", "invalid_cursor"
    detail = "Invalid cursor"


class DocumentNotFoundError(DocumentError):
    """Missing, deleted, or another tenant's document: one answer."""

    status, title, code = 404, "Not Found", "document_not_found"
    detail = "Document not found"


class IngestionNotRetryableError(DocumentError):
    status, title, code = 409, "Conflict", "ingestion_not_retryable"
    detail = "The document's ingestion is in progress or already finished"


class ReindexNotAllowedError(DocumentError):
    """Only a live document whose ingestion is ``ready`` can be re-indexed (G2.9)."""

    status, title, code = 409, "Conflict", "reindex_not_allowed"
    detail = "Only a document whose ingestion is ready can be re-indexed"


class TrustTransitionNotAllowedError(DocumentError):
    """A review decision that the trust state machine does not allow (G2.10, migration 0015)."""

    status, title, code = 409, "Conflict", "trust_transition_not_allowed"
    detail = "This review decision is not allowed for the document's current trust level"


class OwnerApprovalRequiredError(DocumentError):
    """Releasing a quarantined document is an owner's decision (trust matrix T18, 0018)."""

    status, title, code = 403, "Forbidden", "owner_approval_required"
    detail = "Only a workspace owner can approve a quarantined document"


class DocumentNotScreenedError(DocumentError):
    """No screening record yet: still ingesting, or ingested before G2.10 (re-index screens it)."""

    status, title, code = 409, "Conflict", "document_not_screened"
    detail = "The document has not been screened yet; re-index it to screen it"


class StorageUnavailableError(DocumentError):
    status, title, code = 503, "Service Unavailable", "storage_unavailable"
    detail = "Document storage is temporarily unavailable"
