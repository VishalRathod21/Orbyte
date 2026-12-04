"""Qdrant client factory, readiness check and the tenant-aware vector store (ADR-0022, ADR-0025).

The only module that imports ``qdrant_client`` (enforced by import-linter and a unit test).
``TenantVectorStore`` is the only way application code reaches vectors: every operation names a
tenant, and the tenant filter is built here, never by a caller.

Each process builds its client from its own settings, so the same check authenticates with the
read-only key in the API (``/readyz``) and with the admin key in the worker
(``nexus.system.dependency_check``).
"""

from __future__ import annotations

import re
import uuid
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

import httpx

# Note (G2.3, ADR-0026): with FastEmbed installed, qdrant-client imports FastEmbed and ONNX Runtime
# itself (at import and again whenever a client is constructed) for helpers Nexus never uses. Every
# process that talks to Qdrant therefore carries those libraries (about 30 MB measured on Windows),
# the general worker included. Accepted: it is library code only, never the model, which is loaded
# solely by the embedding processes (api, ingest-worker).
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from nexus.core.config import QdrantAccess, Settings

# qdrant-client warns whenever an API key is sent over plain HTTP. Settings allow http:// only
# outside staging/production (isolated internal network, ADR-0022), so the warning is silenced
# only there; deployed environments must use https and never trigger it.
_INSECURE_KEY_WARNING = "Api key is used with an insecure connection"


def create_qdrant_client(settings: Settings) -> AsyncQdrantClient:
    """REST client with this process's key. Construction does no network I/O."""
    if settings.qdrant_url is None or settings.qdrant_api_key is None:
        raise ValueError("Qdrant is not configured (NEXUS_QDRANT_URL / NEXUS_QDRANT_API_KEY)")
    with warnings.catch_warnings():
        if not settings.is_deployed:
            warnings.filterwarnings("ignore", message=_INSECURE_KEY_WARNING, category=UserWarning)
        return AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key.get_secret_value(),
            prefer_grpc=False,
            timeout=settings.qdrant_timeout_seconds,
            # The client would otherwise probe the server version from a background thread at
            # construction; startup must not depend on Qdrant. Versions are pinned and tested.
            check_compatibility=False,
        )


class _CollectionLister(Protocol):
    async def get_collections(self) -> object: ...


class QdrantCheck:
    """Authenticated readiness: listing collections needs a valid key (read access).

    Failures surface only the exception type (see ``health._run_one``), never the key or URL.
    """

    name = "qdrant"

    def __init__(self, client: _CollectionLister) -> None:
        self._client = client

    async def check(self) -> None:
        await self._client.get_collections()


# ---------------------------------------------------------------------------- tenant vector store

COLLECTION_PREFIX: Final = "nexus_chunks__"
# The complete payload of a point: identifiers only. Chunk text stays in PostgreSQL.
PAYLOAD_KEYS: Final = frozenset(
    {"tenant_id", "document_id", "chunk_id", "chunk_index", "embedding_model"}
)
UPSERT_BATCH: Final = 256
_MODEL_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")


class VectorStoreError(Exception):
    """A vector store request was refused. Not worth retrying."""


class VectorStoreUnavailableError(VectorStoreError):
    """The vector store could not be reached or answered with a server error. Retryable."""


class VectorStoreAccessError(VectorStoreError):
    """A read-only store was asked to change data (ADR-0022: the API never writes vectors)."""


class VectorStoreConfigError(VectorStoreError):
    """An existing collection does not match the embedding model's vector size or distance."""


@dataclass(frozen=True, slots=True)
class ChunkVector:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    vector: Sequence[float]


@dataclass(frozen=True, slots=True)
class VectorHit:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    score: float


def collection_name(embedding_model: str, dim: int) -> str:
    """One collection per embedding model and size, so vectors of two models never mix."""
    slug = _MODEL_SLUG_RE.sub("_", embedding_model.lower()).strip("_")
    if not slug or len(slug) > 100 or not 1 <= dim <= 8192:
        raise ValueError("invalid embedding model or dimension")
    return f"{COLLECTION_PREFIX}{slug}__d{dim}"


def _unavailable_or_refused(exc: Exception) -> VectorStoreError:
    """Server errors, rate limits and transport failures are retryable; other refusals are not."""
    if isinstance(exc, UnexpectedResponse):
        status = exc.status_code or 0
        if status >= 500 or status in {408, 429}:
            return VectorStoreUnavailableError(f"vector store answered {status}")
        return VectorStoreError(f"vector store refused the request ({status})")
    return VectorStoreUnavailableError(f"vector store unreachable ({type(exc).__name__})")


_TRANSPORT_ERRORS: Final = (
    UnexpectedResponse, ResponseHandlingException, httpx.HTTPError, OSError, TimeoutError,
)  # fmt: skip


def _tenant_filter(
    tenant_id: uuid.UUID,
    document_id: uuid.UUID | None = None,
    exclude_documents: Sequence[uuid.UUID] = (),
) -> models.Filter:
    must: list[Any] = [
        models.FieldCondition(key="tenant_id", match=models.MatchValue(value=str(tenant_id)))
    ]
    if document_id is not None:
        must.append(
            models.FieldCondition(
                key="document_id", match=models.MatchValue(value=str(document_id))
            )
        )
    if not exclude_documents:
        return models.Filter(must=must)
    # Exclusion only ever narrows the tenant filter above; it can't widen it.
    must_not: list[Any] = [
        models.FieldCondition(
            key="document_id",
            match=models.MatchAny(any=[str(d) for d in exclude_documents]),
        )
    ]
    return models.Filter(must=must, must_not=must_not)


class TenantVectorStore:
    """Tenant-scoped access to chunk vectors.

    * Every method takes the tenant explicitly and filters on it; there is no unfiltered search,
      count or delete. Search results whose payload names another tenant are dropped.
    * Payloads hold identifiers only (``PAYLOAD_KEYS``), never chunk text.
    * Constructed with the process's declared Qdrant access: a ``read_only`` store refuses every
      change locally, before any request (the server refuses them too, ADR-0022).
    """

    def __init__(self, client: AsyncQdrantClient, *, access: QdrantAccess) -> None:
        self._client = client
        self._access = access
        self._ready: set[str] = set()

    @property
    def writable(self) -> bool:
        return self._access is QdrantAccess.ADMIN

    def _require_admin(self) -> None:
        if not self.writable:
            raise VectorStoreAccessError("this process holds read-only vector store access")

    async def ensure_collection(self, embedding_model: str, dim: int) -> str:
        """Create the model's collection if needed (admin only); verify it if it exists."""
        self._require_admin()
        name = collection_name(embedding_model, dim)
        if name in self._ready:
            return name
        try:
            if not await self._client.collection_exists(name):
                try:
                    await self._client.create_collection(
                        collection_name=name,
                        vectors_config=models.VectorParams(
                            size=dim, distance=models.Distance.COSINE
                        ),
                    )
                except UnexpectedResponse:
                    if not await self._client.collection_exists(name):  # not a creation race
                        raise
            info = await self._client.get_collection(name)
            vectors = info.config.params.vectors
            if (
                not isinstance(vectors, models.VectorParams)
                or vectors.size != dim
                or vectors.distance != models.Distance.COSINE
            ):
                raise VectorStoreConfigError(f"collection {name} has different vector parameters")
            # Idempotent: a creator that stopped before indexing is repaired by the next caller.
            await self._client.create_payload_index(
                collection_name=name,
                field_name="tenant_id",
                field_schema=models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD,
                                                       is_tenant=True),
            )  # fmt: skip
            await self._client.create_payload_index(
                collection_name=name,
                field_name="document_id",
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
        except VectorStoreError:
            raise
        except _TRANSPORT_ERRORS as exc:
            raise _unavailable_or_refused(exc) from None
        self._ready.add(name)
        return name

    async def upsert_chunks(
        self,
        tenant_id: uuid.UUID,
        *,
        embedding_model: str,
        dim: int,
        chunks: Sequence[ChunkVector],
    ) -> None:
        """Idempotent: a chunk's id is its point id, so a retry overwrites the same points."""
        self._require_admin()
        name = await self.ensure_collection(embedding_model, dim)
        points = []
        for chunk in chunks:
            if len(chunk.vector) != dim:
                raise VectorStoreError("vector size does not match the embedding model")
            points.append(
                models.PointStruct(
                    id=str(chunk.chunk_id),
                    vector=[float(v) for v in chunk.vector],
                    payload={
                        "tenant_id": str(tenant_id),
                        "document_id": str(chunk.document_id),
                        "chunk_id": str(chunk.chunk_id),
                        "chunk_index": chunk.chunk_index,
                        "embedding_model": embedding_model,
                    },
                )
            )
        try:
            for start in range(0, len(points), UPSERT_BATCH):
                await self._client.upsert(
                    collection_name=name, points=points[start : start + UPSERT_BATCH], wait=True
                )
        except _TRANSPORT_ERRORS as exc:
            raise _unavailable_or_refused(exc) from None

    async def delete_document(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
        """Remove a document's points from every chunk collection (admin only, idempotent)."""
        self._require_admin()
        selector = models.FilterSelector(filter=_tenant_filter(tenant_id, document_id))
        try:
            collections = (await self._client.get_collections()).collections
            for collection in collections:
                if collection.name.startswith(COLLECTION_PREFIX):
                    await self._client.delete(
                        collection_name=collection.name, points_selector=selector, wait=True
                    )
        except _TRANSPORT_ERRORS as exc:
            raise _unavailable_or_refused(exc) from None

    async def count_document_everywhere(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> int:
        """Points of one document of one tenant across every chunk collection (Milestone 4.1:
        verifies a purge over exactly the collections ``delete_document`` covers)."""
        total = 0
        try:
            collections = (await self._client.get_collections()).collections
            for collection in collections:
                if collection.name.startswith(COLLECTION_PREFIX):
                    result = await self._client.count(
                        collection_name=collection.name,
                        count_filter=_tenant_filter(tenant_id, document_id),
                        exact=True,
                    )
                    total += int(result.count)
        except _TRANSPORT_ERRORS as exc:
            raise _unavailable_or_refused(exc) from None
        return total

    async def count_document(
        self, tenant_id: uuid.UUID, document_id: uuid.UUID, *, embedding_model: str, dim: int
    ) -> int:
        """Points of one document of one tenant (0 when the collection does not exist)."""
        name = collection_name(embedding_model, dim)
        try:
            if not await self._client.collection_exists(name):
                return 0
            result = await self._client.count(
                collection_name=name,
                count_filter=_tenant_filter(tenant_id, document_id),
                exact=True,
            )
        except _TRANSPORT_ERRORS as exc:
            raise _unavailable_or_refused(exc) from None
        return int(result.count)

    async def search(
        self,
        tenant_id: uuid.UUID,
        *,
        embedding_model: str,
        dim: int,
        vector: Sequence[float],
        limit: int,
        exclude_documents: Sequence[uuid.UUID] = (),
    ) -> list[VectorHit]:
        """Nearest chunks of this tenant only. No collection yet means no results.

        ``exclude_documents`` (G2.10: quarantined documents) are left out of the search itself, so
        they do not take result slots; callers still filter authoritatively in PostgreSQL.
        """
        if len(vector) != dim:
            raise VectorStoreError("vector size does not match the embedding model")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        name = collection_name(embedding_model, dim)
        try:
            if not await self._client.collection_exists(name):
                return []
            response = await self._client.query_points(
                collection_name=name,
                query=[float(v) for v in vector],
                query_filter=_tenant_filter(tenant_id, exclude_documents=exclude_documents),
                limit=limit,
                with_payload=sorted(PAYLOAD_KEYS),
                with_vectors=False,
            )
        except _TRANSPORT_ERRORS as exc:
            raise _unavailable_or_refused(exc) from None
        hits: list[VectorHit] = []
        for point in response.points:
            payload = point.payload or {}
            # Defence in depth: the filter already confines results to this tenant, and the
            # collection to this model; a point recorded for another model is never returned.
            if payload.get("tenant_id") != str(tenant_id):
                continue
            if payload.get("embedding_model") != embedding_model:
                continue
            try:
                hits.append(
                    VectorHit(
                        chunk_id=uuid.UUID(str(payload["chunk_id"])),
                        document_id=uuid.UUID(str(payload["document_id"])),
                        chunk_index=int(payload["chunk_index"]),
                        score=float(point.score),
                    )
                )
            except (KeyError, ValueError, TypeError):
                continue  # a malformed point is never returned
        return hits
