# ADR-0025: Document ingestion and tenant-isolated vectors (task G2.2)

- **Status:** Accepted (task G2.2).
- **Date:** 2026-11-25
- **Builds on:** ADR-0018 (tenant tasks), ADR-0022 (Qdrant, split keys), G2.1 documents (migration
  0013).
- **Security review:** this ADR is the review required by ADR-0015 for the new system purpose
  `task.document_ingestion`.

## Context
G2.1 stores uploaded text and its metadata. Retrieval-augmented answers need the text split into
chunks and those chunks embedded and searchable, without ever letting one tenant's content reach
another. Qdrant is shared by all tenants; PostgreSQL already isolates tenants with forced
row-level security.

## Decision

### 1. PostgreSQL holds text; Qdrant holds identifiers and vectors
- `document_chunks` (migration 0014) stores each chunk's text, its character offsets into the
  normalized document text and a SHA-256. Append-only for every role.
- A Qdrant point's id is its chunk's id. Its payload is exactly `tenant_id`, `document_id`,
  `chunk_id`, `chunk_index`, `embedding_model`. No text is stored in Qdrant.
- Retrieval searches Qdrant, then loads the text from PostgreSQL in the caller's tenant context,
  keeping only chunks of live documents whose ingestion is `ready` with the same embedding model. A
  vector hit that does not load is dropped. A wrong Qdrant filter alone therefore can't expose
  text, and deleted documents disappear from results immediately, before their vectors are removed.

### 2. One collection per embedding model, shared by tenants
- Name `nexus_chunks__<model slug>__d<dimension>`, cosine distance. Vectors from two models never
  share a collection, so the fake vectors of G2.2 can't mix with the real model of G2.3.
- `tenant_id` is a keyword payload index with `is_tenant=true` (a storage optimisation, not access
  control, ADR-0022); `document_id` is indexed for deletion.
- `nexus.core.vectorstore.TenantVectorStore` is the only access path. Every operation takes the
  tenant explicitly and builds the tenant filter itself; there is no unfiltered search, count or
  delete. Results whose payload names another tenant are dropped.
- Collections are created and written only by the worker (admin key). The API's store is
  `read_only` and refuses every change locally; the server refuses them too.

### 3. Ingestion is a tenant task with a new reviewed purpose
- Tasks `nexus.tenant.documents.ingest` and `nexus.tenant.documents.deindex` run on the `ingest`
  queue under the framework of ADR-0018: tenant id from the server-resolved principal at publish
  time, fresh tenant-scoped context per transaction, no user, rejections audited and
  dead-lettered, transient errors retried with backoff.
- **New purpose `task.document_ingestion` (actor `task`).** It can only do what any task context
  can: read and write its own tenant's rows under RLS. It adds no cross-tenant capability, no user
  identity and no membership, role or invitation power (migration 0007 still refuses those). The
  two tasks need `documents:write` to be published, by a user session or an API key.
- The API publishes after its transaction commits, through its own Celery app (built by
  `nexus.tasks.app`, which `nexus.worker` re-exports). Publishing is best effort; a lost publish
  leaves the ingestion `pending`, and `POST /v1/documents/{id}/ingestion` publishes it again.

### 4. Retry-safe, idempotent processing
- `document_ingestions` is a state machine enforced by a trigger:
  `pending → processing | cancelled`; `processing → processing | ready | failed | cancelled |
  pending`; `failed → pending | cancelled`; `ready` and `cancelled` are final.
- Chunking and embedding parameters are frozen by the first attempt. Chunk ids are derived from the
  document id and position; chunk rows use `ON CONFLICT DO NOTHING` and are verified afterwards;
  Qdrant upserts overwrite the same point ids. Redeliveries and duplicate jobs are therefore
  harmless, and a duplicate of a finished job does nothing.
- Retryable failures (storage or vector store unavailable, lost database connections) are retried
  three times with backoff; when the last attempt fails the ingestion is recorded as `failed` with
  a fixed error code. Final failures (`object_missing`, `content_mismatch`, ...) are not retried.
- No idempotency key is used: its Redis lock would block a redelivery after a worker crash for the
  lock's lifetime, and every step is idempotent anyway.

### 5. Deletion
Soft deletion publishes `deindex`, which removes the document's points only if the document is
really deleted (a forged message for a live document does nothing). An ingestion that finds its
document deleted cancels itself and removes any points it wrote. Chunk rows stay (append-only).

## Consequences
- Search can't return text without passing PostgreSQL's RLS and liveness checks.
- A deleted document's vectors may linger until `deindex` runs; they are never returned.
- Re-ingesting a document with new chunking parameters is not supported; a new upload is needed.
- G2.2 vectors are fake (word feature hashing). G2.3 must add the real model behind the same
  interface, with a setting that refuses the fake embedder in staging and production.

## Alternatives considered
- **Text in the Qdrant payload:** simpler retrieval, but a filter mistake would leak content and
  deletion would be needed in two places. Rejected.
- **One collection per tenant:** strong separation but unbounded collections; Qdrant recommends
  payload partitioning for many tenants. Rejected for now.
- **Ingestion in the API process:** would need the admin key in request handling (ADR-0022) and
  would tie a request to a long job. Rejected.
