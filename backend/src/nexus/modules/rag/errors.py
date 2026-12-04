"""RAG errors mapped to RFC 9457 responses. ``code`` is the stable, machine-readable part.

Details are fixed strings: questions, document text and internals are never echoed. Gateway
failures keep their own errors (``nexus.modules.gateway.errors``).
"""

from __future__ import annotations

from typing import ClassVar


class RagError(Exception):
    status: ClassVar[int] = 500
    title: ClassVar[str] = "Internal Server Error"
    code: ClassVar[str] = "rag_failed"
    detail: ClassVar[str] = "The question could not be answered"

    def __init__(self) -> None:
        super().__init__(self.code)


class RetrievalNotConfiguredError(RagError):
    status, title, code = 503, "Service Unavailable", "retrieval_not_configured"
    detail = "Document retrieval is not configured on this server"


class EmbeddingModelUnavailableResponseError(RagError):
    status, title, code = 503, "Service Unavailable", "embedding_model_unavailable"
    detail = "The embedding model is not available on this server"


class EmbeddingFailedError(RagError):
    status, title, code = 503, "Service Unavailable", "embedding_failed"
    detail = "The question could not be embedded"


class VectorStoreUnavailableResponseError(RagError):
    status, title, code = 503, "Service Unavailable", "vector_store_unavailable"
    detail = "The vector store is temporarily unavailable"


class RetrievalFailedError(RagError):
    status, title, code = 502, "Bad Gateway", "retrieval_failed"
    detail = "The vector store refused the search"
