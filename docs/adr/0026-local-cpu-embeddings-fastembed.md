# ADR-0026: Local CPU embeddings with FastEmbed (task G2.3)

- **Status:** Accepted (task G2.3).
- **Date:** 2026-11-25
- **Builds on:** ADR-0022 (Qdrant, split keys), ADR-0025 (ingestion and tenant vectors).
- **Evidence:** the G2.3 feasibility benchmark (Windows 11 host and a `python:3.12-slim-bookworm`
  container limited to 8 CPUs; laptop not measured).

## Context
G2.2 indexed documents with a deterministic fake embedder. Real retrieval needs a real model,
without a GPU, a paid service or an external API, and within the memory of a small deployment.

## Decision

### 1. One approved model, pinned
- `BAAI/bge-small-en-v1.5`, 384 dimensions, through `fastembed==0.9.1` on ONNX Runtime, CPU only.
  FastEmbed loads the quantized ONNX export `Qdrant/bge-small-en-v1.5-onnx-Q`.
- Pinned to revision `aa8f8b060edb00e03bfdd08813a2949946c8ba55` and to the exact size and SHA-256
  of all five files (`nexus.modules.documents.embeddings.BGE_SMALL_EN_V15`). Model id recorded on
  ingestions and vector payloads: `fastembed/BAAI/bge-small-en-v1.5`; collection
  `nexus_chunks__fastembed_baai_bge_small_en_v1_5__d384`.
- ONNX Runtime threads are **always 4** and each inference call embeds **at most 8 texts**. Both
  are constants, not settings. In the benchmark, the default thread setting inside a CPU-limited
  container sized its pool from all host CPUs and gave erratic latency (p95 48–58 ms against
  23 ms with 4 threads); batches above 8 raised peak memory (which is not given back) without
  being faster.
- Inference is serialized per process (one call at a time), so memory stays at the measured
  single-batch peak.

### 2. Same embedding for documents and queries
Ingestion and retrieval call the same `Embedder.embed`: same model, no instruction prefix (optional
for bge v1.5), same text normalization (`chunking.normalize`; queries are also stripped), and unit
length guaranteed by the adapter.

### 3. Offline at runtime; a separate Linux download job
- A one-off job, `nexus embedding-model pull --cache-dir DIR` (Compose service
  `embedding-model-pull`, profile `models`), downloads only the pinned files of the pinned revision
  into a named volume on Linux, verifies sizes and digests, and runs one embedding. It exits
  non-zero on any mismatch. It needs network access and no secrets. A cache built on Windows is
  never used: FastEmbed's own metadata written on Windows fails its Linux check (found in the
  benchmark), and the volume is filled only by this job.
- Runtime processes mount the volume read-only. Before the first load the adapter re-verifies all
  files against the pins and hands FastEmbed the verified directory directly
  (`specific_model_path`), so FastEmbed performs no cache lookup and no download.
  `HF_HUB_OFFLINE=1` is set as well. A missing or altered file is an error
  (`embedding_model_unavailable`), never a download.
- `nexus embedding-model verify --cache-dir DIR` checks a cache offline.

### 4. Two independent model processes, loaded lazily
- **api:** query embedding for `ChunkRetriever` (built at startup, model loaded on the first query;
  no endpoint uses it before G2.4). Read-only Qdrant key as before.
- **ingest-worker:** a new Compose service, the only consumer of the `ingest` queue:
  `nexus worker --queues=ingest --pool=threads --concurrency=1`, so one process, one task at a time
  and one model instance. It holds the admin Qdrant key.
- The general worker no longer consumes `ingest` and has no embedding settings, so it never loads a
  model. `nexus worker` refuses embedding settings unless started with exactly the ingest-worker's
  arguments, and refuses to start the ingest-worker while the cache is missing or altered. Queued
  ingestions then wait in RabbitMQ instead of failing.
- The model is loaded only by the two embedding processes, on first use. FastEmbed's *libraries*
  are a different matter: with FastEmbed installed, `qdrant-client` 1.20 imports FastEmbed and ONNX
  Runtime itself, at import and again whenever a client is constructed, for helpers Nexus never
  uses. Every process that talks to Qdrant therefore carries them, the general worker included:
  about 30 MB measured on Windows (`nexus.main` import plus client construction: 186 MB, against
  157 MB with FastEmbed unavailable). **Accepted**: library code only, far below the general
  worker's 1g limit, and the api and ingest-worker load the libraries anyway. Hiding FastEmbed
  from `qdrant-client` was tried and removed (amendment below): it covered only the import, not
  client construction, and patching qdrant-client internals would be fragile.
- No shared embedding service: the benchmark measured two concurrent model processes at 574 MB
  combined (Linux container) with query latency p95 6 ms while ingestion ran.

### 5. Configuration
- `NEXUS_EMBEDDING_PROVIDER`: unset (does not embed), `fastembed`, or `fake`. `fake` is refused in
  staging/production. There is no other provider and no fallback: an embedding failure fails the
  ingestion (`embedding_failed`, `embedding_model_unavailable`) or the retrieval call.
- `NEXUS_EMBEDDING_CACHE_DIR`: absolute path, required with `fastembed`.

### 6. Models never mix
Vectors of different models or sizes live in different collections (ADR-0025). A document keeps
the model of its first attempt (`embedding_model_changed` otherwise). Search also drops any point
whose payload names another model, and retrieval loads chunk text only for ingestions recorded with
the same model **and** size. No migration was needed.

## Consequences
- The backend image grows by about 210 MB of installed packages (FastEmbed, ONNX Runtime,
  tokenizers, Pillow, ...); the built image measured 524 MB. It contains no model.
- Memory limits: api 512m and ingest-worker 768m, both measured in their containers in the G2.4
  smoke test (see the amendment below).
- The ingest-worker cannot start before the download job has run once, so `up --profile app` (and
  CI's Compose smoke test) need the pull step first.
- Documents ingested with the fake model stay in the fake collection and are not found by real
  queries; they need re-ingestion as new documents.

## Amendment (G2.3 completion, 2026-11-25)
The first G2.3 implementation hid FastEmbed (a `None` entry in `sys.modules`) while
`nexus.core.vectorstore` imported `qdrant-client`. Review found it ineffective:
`FastEmbedMisc.is_installed()` retries the import on every client construction (it caches only a
positive result), and every api and worker container constructs a client at startup. The workaround
and the test that only checked module import were removed; the overhead is accepted as described in
section 4. The embeddings module itself still imports FastEmbed lazily, which a test checks for
that module alone.

Also found in the completion review: with the `threads` pool, the task thread's event loop (and
its database, Redis, S3 and Qdrant connections) was never closed on graceful shutdown, because the
shutdown handler only closed the main thread's loop. Celery's threads pool waits for running tasks
before `worker_shutdown`; the handler now also closes the loops of task threads that have exited
(`AsyncRunner.close_finished_threads`), never a live or running one. The model and ONNX Runtime
session have no disposal API and hold only memory and read-only files: process exit releases them.

Container measurements (G2.4 smoke test, isolated Compose project on Docker Desktop/WSL2, x86-64
workstation; `docker stats` at about 1 s intervals, so short peaks can be missed): api 172 MiB idle,
349 MiB with the model loaded, 373 MiB peak under 8 concurrent retrieval queries (limit 512m kept);
ingest-worker 143 MiB idle, 337 MiB after its first ingestion, 448 MiB peak while ingesting a
184-chunk document (limit 768m kept, no longer provisional); no restarts or OOM kills. The laptop
remains unmeasured.
