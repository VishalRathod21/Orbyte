# Documents: API guide (tasks G2.1 and G2.2)

Upload, list, read metadata and soft-delete text documents. Every upload is then ingested in the
background: chunked, embedded and indexed for retrieval (G2.2, ADR-0025). Answers are a later
milestone.

## Rules

- **Formats:** `text/plain` (`.txt`) and `text/markdown` (`.md`, `.markdown`), UTF-8 only. The file
  extension must match the content type.
- **Size:** 1 byte to 10 MiB. The limit is enforced while the body is read, so a missing or wrong
  `Content-Length` changes nothing.
- **Request format:** the file itself is the request body. There is no multipart form.
- **File name:** a display name of 1–255 characters, passed as the `filename` query parameter. It
  may not contain `/`, `\`, `< > : " | ? *`, control or invisible characters, start with a dot, or
  have leading or trailing spaces. It is never used as a path or as part of a storage key.
- **Permissions:** `documents:read` to list and read, `documents:write` to upload and delete. Both
  a user session (bearer token) and an API key (`X-API-Key`) are accepted.
- **Isolation:** a workspace sees only its own documents. Another workspace's document id answers
  404, exactly like an id that does not exist.

## Endpoints

### `POST /v1/documents?filename=<name>`

```bash
curl -X POST "$NEXUS/v1/documents?filename=plan.md" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: text/markdown" \
  --data-binary @plan.md
```

`201 Created`:

```json
{
  "id": "0193a5c2-…",
  "filename": "plan.md",
  "content_type": "text/markdown",
  "size_bytes": 58,
  "content_sha256": "9f2c…",
  "created_by_type": "user",
  "created_by": "0193a5b0-…",
  "created_at": "2026-11-24T19:10:02.123456Z"
}
```

### `GET /v1/documents?limit=50&cursor=<cursor>`

Newest first. `limit` is 1–100 (default 50). Pass `next_cursor` back as `cursor` for the next page;
it is `null` on the last page.
Optional `trust=clean|flagged|approved|quarantined|unscreened` narrows the list to one trust level
(G2.10 review queue).

```json
{"items": [{"id": "…", "filename": "plan.md", "…": "…"}], "next_cursor": null}
```

### `GET /v1/documents/{id}`

The same object as the upload response. Metadata only: there is no content download yet.

### `DELETE /v1/documents/{id}`

`204 No Content`. A **soft delete**: the document disappears from listing and lookup, and a second
delete answers 404. The database row is kept, marked with the time and the principal who deleted
it, and can't be undeleted. Milestone 4.1: the deletion schedules a **permanent purge** after the
workspace's grace period (7 days by default). The retention-worker then deletes the stored bytes,
the extracted text (chunks), every derived row and the vectors, and leaves a tombstone row
(`purged_at`, the name replaced by `purged`), unless a legal hold applies. Citations of the
document then show `availability: "purged"` with a placeholder name. See
[operations.md](operations.md), "Retention and purging".

### `POST /v1/documents/{id}/ingestion`

`documents:write`. `202 Accepted` with the document. Publishes the ingestion again when its status
is `pending` (for example, the broker was unreachable at upload), `failed` (it goes back to
`pending`), or `processing` without progress for 15 minutes. Otherwise `409
ingestion_not_retryable`.

## Ingestion

Every document object carries an `ingestion` field:

```json
"ingestion": {"status": "ready", "attempts": 1, "chunk_count": 4, "error_code": null,
              "updated_at": "2026-11-25T08:10:02.123456Z"}
```

| Status | Meaning |
|---|---|
| `pending` | Waiting for the worker |
| `processing` | An attempt is running (or will be retried) |
| `ready` | Chunks are stored and searchable |
| `failed` | Gave up; `error_code` says why. Request it again once the cause is fixed |
| `cancelled` | The document was deleted before ingestion finished |

Error codes: `object_missing` and `content_mismatch` (the stored file is gone or changed),
`storage_unavailable` and `vector_store_unavailable` (an outage that outlasted three retries),
`vector_store_rejected`, `vector_store_not_configured`, `too_many_chunks`, `no_content`,
`invalid_content`, `chunk_mismatch`, `embedding_model_changed`, `embedding_model_unavailable`
(the model cache is missing or altered: run the model download job), `embedding_failed`,
`internal_error`. A worker without embedding settings leaves the ingestion `pending`
(`embedding_not_configured` in its log); in Compose only the ingest-worker consumes ingestions.

- **Chunks:** about 1,200 characters each with 150 characters of overlap, ending at a paragraph,
  line, sentence or word boundary where possible (`NEXUS_INGEST_CHUNK_SIZE`,
  `NEXUS_INGEST_CHUNK_OVERLAP`). Chunk text and its character offsets are stored in PostgreSQL.
- **Vectors:** stored in Qdrant with identifiers only, never text, and always filtered by
  workspace. Since G2.3 they come from the local model `BAAI/bge-small-en-v1.5` (384 dimensions,
  CPU, ADR-0026), embedded by the dedicated ingest-worker; queries are embedded by the api with
  the same model. The deterministic fake embedder remains for tests and local development only.
  Each model has its own collection, so vectors of two models never mix; a document ingested with
  the fake model is not found by real queries.
- **Retries:** an outage of storage or the vector store is retried three times with backoff.
  Duplicate or redelivered jobs change nothing.
- **Large documents (G3.5, ADR-0038):** a document of more than `NEXUS_INGEST_RANGE_CHUNKS`
  chunks (512 by default) is indexed in ranges of that size, one worker task each, on the
  `ingest_bulk` queue. Its first task only prepares it (reads, chunks, stores the chunks); the
  whole document is then screened in one task on the same bulk queue, and no range is indexed
  before that result is stored. Its ingestion stays `processing` until the last range; it becomes `ready`
  (and searchable, with its screening result) only then, exactly like a small document. Between
  two ranges the worker picks up new uploads, so a small upload no longer waits for a whole large
  document. Each range records a checkpoint: requesting a failed ingestion again resumes after the
  last completed range instead of embedding the document from the start. The API reports no range
  progress.
- **Deletion:** deleting a document removes its vectors in the background; it disappears from
  retrieval immediately. Its chunk rows are kept.

Ask questions about ready documents with `POST /v1/rag/query`: see [rag.md](rag.md).

## Re-index recovery (G2.9, ADR-0032)

| Endpoint | Permission | Effect |
|---|---|---|
| `GET /v1/documents/{id}/index-status` | `documents:read` | Stored chunk count vs indexed vectors: `complete`, `partial`, `missing`, `excess`, `not_indexed`, `unavailable` (counts only) |
| `POST /v1/documents/{id}/reindex` | `documents:write` | 202: rebuilds that document's vectors from its stored chunks (only when `ready`; 409 `reindex_not_allowed` otherwise) |
| `POST /v1/documents/reindex` | `tenant:update` (owner/admin, no API keys) | 202: queues a re-index for the workspace's ready documents, by default only incomplete ones; `{only_incomplete, after, limit≤500}` → `{considered, queued, already_complete, unknown, publish_failed, next_after}` |

Re-indexing never changes a document's ingestion state, never indexes pending, failed, cancelled or deleted documents, refuses a different embedding model, and fails (rather than skips) on corrupt stored chunks. Procedure: [operations.md](operations.md).

## Screening and trust (G2.10, ADR-0033)

- **Screening at ingestion.** When ingestion finishes, the document's canonical text and chunks are screened with the same rules used at query time (instruction-like sentences, superseded markers). The result is recorded in the transaction that marks the document `ready`; the text, chunks and offsets are never changed.
- **`trust` in every document response** (`null` until screened):
  `{level, screening_version, screened_by, instruction_findings, flagged_chunks, superseded, screened_at, reviewed_at, review_required}`. Counts only, never the matched text. `screened_by` is `ingestion`, `reindex` or (G3.5) `rescreen` (first screened by a re-screen). The screening fields always describe the document's **first** screening and never change; later screenings are kept in the screening history, and a stricter re-screen outcome records which history entry it is based on.

| Level | Meaning | Retrieval |
|---|---|---|
| `clean` | nothing instruction-like found | normal |
| `flagged` | instruction-like text found, not reviewed | retrieved; citations say `document_trust: flagged`; query-time screening withholds the sentences |
| `approved` | a reviewer accepted it | retrieved (query-time screening still applies) |
| `quarantined` | a reviewer excluded it | **never retrieved or cited** |
| (`unscreened`) | no record: ingested before G2.10; re-indexing screens it | retrieved, labelled `unscreened` |

| Endpoint | Permission | Effect |
|---|---|---|
| `POST /v1/documents/{id}/trust` `{"decision": "approve" \| "quarantine" \| "acknowledge"}` | `tenant:update` (owner/admin, no API keys) | approve: `flagged`/`quarantined` → `approved` (approving a **quarantined** document needs an **owner**: an admin gets 403 `owner_approval_required`, audited as `document.trust_change_denied`; the database enforces the same rule since migration 0018); quarantine: `clean`/`flagged`/`approved` → `quarantined`; acknowledge (G3.5): an `approved` document with `review_required` stays `approved` and the flag is cleared (409 for any other). Every decision clears `review_required`. Audited (`document.trust_changed`, with the decision) |
| `POST /v1/documents/rescreen` | `tenant:update` (owner/admin, no API keys) | 202 `{queued, screening_version}`: screens every ready document again with the current rules (G3.5, ADR-0039; see below). Audited (`documents.rescreen_requested`) |
| `GET /v1/documents?trust=<level>` | `documents:read` | the review queue: one level, including `unscreened` |

Re-indexing never changes a recorded level or review. No review moves a document to `clean` or `flagged`.

### Re-screening (G3.5, ADR-0039)

When the screening rules improve, `POST /v1/documents/rescreen` screens every ready document again from its stored chunks (nothing else changes: text, chunks, offsets, vectors). Trust only ever becomes stricter:

| Before | Newer screening finds | After |
|---|---|---|
| `clean` | something | `flagged` (audited, `document.trust_rescreened`) |
| `clean` | nothing | `clean` |
| `flagged` | anything, or nothing | `flagged`: never cleared automatically |
| `approved` | something the approved screening didn't contain (more findings, or a finding in another chunk) | `approved` with `review_required: true` (audited); retrieval is unchanged |
| `approved` | nothing new | `approved` |
| `quarantined` | anything | `quarantined` |
| (`unscreened`) | something / nothing | `flagged` (audited) / `clean` |

Every screening (at ingestion, re-index or re-screen) appends a record to an append-only screening history. A document whose latest record already has the current version is skipped, so repeating or resuming a run only does what is left; one document's failure is logged and does not stop the run. The run works through the workspace in pages on the general worker. A reviewer settles a re-review with `acknowledge` or `quarantine`.

## Errors

`application/problem+json` with a stable `code`:

| Status | `code` | Meaning |
|---|---|---|
| 401 / 403 | – | Not authenticated, or the permission is missing (audited) |
| 404 | `document_not_found` | Unknown, deleted, or another workspace's document |
| 413 | `document_too_large` | More than 10 MiB |
| 415 | `unsupported_content_type` | Not `text/plain` or `text/markdown` in UTF-8 |
| 422 | `invalid_filename` | The name breaks the rules above, or its extension doesn't match the type |
| 422 | `empty_document` | No content, or only whitespace |
| 422 | `invalid_content` | Not valid UTF-8 text, or contains a NUL byte |
| 422 | `invalid_cursor` | The cursor was not issued by this API |
| 409 | `ingestion_not_retryable` | The ingestion is running or already finished |
| 409 | `reindex_not_allowed` | Only a `ready` document can be re-indexed |
| 409 | `document_not_screened` | No screening record yet (still ingesting, or ingested before G2.10: re-index it) |
| 403 | `owner_approval_required` | Only a workspace owner can approve a quarantined document (trust matrix T18) |
| 409 | `trust_transition_not_allowed` | The review decision is not allowed from the current level (e.g. approving a clean or already approved document) |
| 503 | `storage_unavailable` | Object storage could not accept the file; nothing was recorded |

Error messages are fixed strings: file names, content and storage details are never echoed.

## Storage and records

- The bytes are written through the `ObjectStorage` interface under
  `tenants/<tenant id>/documents/<document id>/original`, built only from server-generated ids. A
  database constraint ties each row's key to its own tenant and id.
- The metadata row lives in `documents` (migration 0013) under forced row-level security.
- Uploads and deletions write `document.uploaded` and `document.deleted` audit events. The audit
  details hold the size and content type, not the file name.

## Known limits

- The file name travels in the URL query string, so a proxy or client in front of the API may log
  it. The API's own access log records the path only.
- A soft-deleted document's bytes stay in object storage until its purge, 7 days later by default
  (Milestone 4.1).
- An upload is held in memory while it is validated and stored (at most 10 MiB per request).
