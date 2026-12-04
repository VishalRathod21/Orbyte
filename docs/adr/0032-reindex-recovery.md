# ADR-0032: Re-index recovery from canonical PostgreSQL chunks (task G2.9)

- **Status:** Accepted (task G2.9).
- **Date:** 2026-11-25
- **Builds on:** ADR-0025 (ingestion, tenant vectors), ADR-0018 (tenant tasks), ADR-0015
  (system purposes), ADR-0031 (design sketch in docs/rag-trust.md).

## Context
- **The gap.** Qdrant is an index; PostgreSQL holds every chunk's text, offsets and SHA-256,
  append-only for every role. If Qdrant data is lost or partial, documents stay `ready` but
  retrieval silently finds nothing for them.
- **Constraints.** Recovery must not:
  - create duplicates or mix embedding models;
  - make ineligible documents searchable;
  - touch other tenants;
  - delete collections;
  - need a schema change or a new system-wide privilege.

## Decision
1. **One operation, per document:** `DocumentIngestor.reindex`, run only by the ingest-worker
   (the process holding the model and the admin Qdrant key).
   - **Eligibility.** In the tenant's RLS context it locks the ingestion row and skips (without
     writing) anything not live and `ready`: pending, processing, failed, cancelled, deleted,
     unknown, or another tenant's.
   - **Model check.** The recorded `embedding_model`/`embedding_dim` must equal the worker's
     embedder, or it fails with `embedding_model_mismatch`. Missing metadata fails with
     `index_metadata_missing`.
   - **Integrity.** Stored chunks must match the recorded `chunk_count`, contiguous positions,
     the deterministic chunk ids, their SHA-256 and their offsets. Any corruption fails the
     document (`chunk_integrity_failed`); nothing is skipped or written.
   - **Write.** Embedding in batches of at most 8, then upsert under the chunk ids: repeats,
     redeliveries and retries after partial uploads overwrite the same points.
   - **Deletion race.** After writing, the deletion state is re-read. A document deleted
     meanwhile has its vectors removed through the existing de-index path.
   - **Verification.** The point count must equal the chunk count. Fewer is retryable; more is
     reported, never deleted.
   - **No state change.** The ingestion record is never changed, so a failed re-index leaves the
     document `ready` and re-indexable.
2. **Task.** `nexus.tenant.documents.reindex`: the existing reviewed purpose
   `task.document_ingestion`, the `ingest` queue, the same retry policy (outages retried with
   backoff; a final failure is logged and returned). Logs carry counts and states only.
3. **Triggers and authorization:**
   - `POST /v1/documents/{id}/reindex`: `documents:write`, session or API key. 404 for missing,
     foreign or deleted documents, 409 `reindex_not_allowed` unless `ready`. Audited
     (`document.reindex_requested`).
   - `POST /v1/documents/reindex`: workspace-wide, **`tenant:update`** (owners and admins, user
     sessions only: API keys can never hold it). Lists the caller's ready documents under RLS
     within the request (keyset-paginated, at most 500 per call). Optionally only those whose
     index is incomplete. Queues one task each and audits one `documents.reindex_requested`
     event with counts.
   - `GET /v1/documents/{id}/index-status`: `documents:read`. Stored chunk count vs indexed
     points (read-only key): `complete`, `partial`, `missing`, `excess`, `not_indexed` or
     `unavailable`. Counts only.
4. **No deployment-wide trigger.** Re-indexing every tenant at once would need a new system
   purpose and its ADR-0015 security review. Recovery is run per workspace by its owner or admin,
   which is the narrowest model that covers disaster recovery.

## Consequences
- Lost or partial vectors can be rebuilt from PostgreSQL alone, safely and repeatably. No
  migration was needed: only a read of the existing `chunk_count` column was added.
- A model change is not a re-index: it needs re-ingestion into the new model's collection
  (refused here by design).
- Recovering many workspaces requires each workspace's owner or admin, or a future reviewed
  operator command.
