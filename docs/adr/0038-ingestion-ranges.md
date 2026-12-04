# ADR-0038: Large documents indexed in checkpointed chunk ranges; configurable embedding threads

- **Status:** Accepted (G3.5, workstream C)
- **Date:** 2026-11-27

## Context
The G3.5 baseline (workstation, real FastEmbed model, throwaway containers) measured:

* a 10 MiB document (13,464 chunks) took 507.7 s from upload to `ready`, 91% of it embedding;
* a 64 KiB upload sent right behind it waited 507.5 s: one ingest task per document on a
  single-process worker means head-of-line blocking for the whole large document;
* a failure late in a large document re-embedded everything on retry (no checkpoint);
* embedding throughput was 19.2 chunks/s at 4 ONNX threads and 29.0 at 8 with the same memory
  (larger batches were slower), but the thread count was fixed in code.

The ingest-worker must stay one process holding one model instance (ADR-0026: memory), and no
document may become searchable before it is screened (ADR-0033).

## Decision

1. **Ranges.** A document of more than `NEXUS_INGEST_RANGE_CHUNKS` chunks (default 512) is
   indexed in ranges. The ingest task claims, reads, chunks, stores chunks and screens the whole
   document exactly as before, then records the screening result and a checkpoint at zero in a
   new table `document_ingestion_progress` (migration 0016), indexes the first range and
   publishes the next range as a separate task. Each range task embeds and upserts its chunks
   (read back from PostgreSQL and integrity-checked), advances the checkpoint with a
   compare-and-set and publishes the next one. The last range advances the checkpoint, copies
   the recorded screening result into `document_trust` and marks the ingestion `ready` in one
   transaction, so the "never searchable unscreened" rule is unchanged. Documents of one range
   or fewer take the old single-task path unchanged (no progress row).

   **Amended 2026-11-28 (G3.5 follow-up).** The ingest task of a large document now only
   *prepares* it (claims, reads, chunks, stores the chunks). Screening the whole document moved
   to its own task (`screen_large`) and the first range to an ordinary range task, both on
   `ingest_bulk`. The screening task rebuilds the text from the stored chunks (checked against
   their hashes; the same canonical text re-indexing uses), stores the result with the
   checkpoint, and publishes range zero. `index_range` still refuses to run without that
   record, so a range can never be indexed before the document was screened, whatever order
   messages arrive in. The step is idempotent (a duplicate finds the checkpoint and resumes
   there) and has its own idempotency key (`<document>:screen:<attempt>`). Reason: the first
   task ran on the queue small uploads share and held them for about 80 s behind a 10 MiB
   document; see Measurements.
2. **A second queue, same worker.** Range tasks go to a new `ingest_bulk` queue. The
   ingest-worker consumes `ingest,ingest_bulk` (`nexus worker` refuses any other shape for an
   embedding worker). Between two tasks the worker takes the next message from either queue, so
   a new upload waits at most about one range behind a large document. Still one process, one
   task at a time, one model.
3. **Resumption and duplicates.** A retry (automatic or requested) resumes at the checkpoint and
   reuses the recorded screening result. Range messages carry an idempotency key
   `(document, start, attempt)`; a stale or duplicate message finds the checkpoint moved and is
   skipped, and of two concurrent deliveries only one compare-and-set wins (the loser's upserts
   rewrite the same points). If a worker dies after committing a range but before publishing
   the next, the redelivered message sees the checkpoint at its own end and publishes the next
   range again, so the chain cannot stall. Each advance refreshes the ingestion's `updated_at`,
   so a long chain is not mistaken for an abandoned attempt (15 minutes).
4. **No principal can enqueue a range** (`enqueue_permission=None`); only the chain publishes
   it, for the tenant of the running task. Payloads are validated (canonical UUID, bounded
   integer start).
5. **Threads are configurable**: `NEXUS_EMBEDDING_THREADS` (1–32, default 4). The default stays
   4 until the laptop is measured; the workstation result is not a laptop result.

The progress table has forced row-level security, a guard trigger (starts at zero, only moves
forward, never past the total; identity and screening result immutable) and no delete or
truncate for any role.

## Consequences

* Head-of-line blocking is bounded by one range instead of one document.
* A failure in a large document costs at most one range of repeated embedding.
* Range progress is not shown in the API (an ingestion stays `processing`); adding it would be
  an API change and was not approved.
* Screening still runs once over the whole document (about 38 s for 10 MiB) and is not split.
  Since the follow-up it is one task on the bulk queue, so it is the longest single task a small
  upload can wait behind.
* A rare duplicate delivery of the ingest task itself can embed one range twice (correct, only
  wasted work).

## Measurements
See `docs/reports/g3.5/` (before/after, 4 vs 8 threads, workstation only).
