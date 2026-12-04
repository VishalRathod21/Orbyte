# RAG quality, evaluation and reliability (task G2.5)

What has been measured about Nexus document question answering, how to reproduce it, and what has
**not** been validated. Decisions: [ADR-0028](adr/0028-rag-evaluation-and-retrieval-threshold.md).

Three different things are kept apart:

| | How | Status |
|---|---|---|
| **1. Retrieval quality** | Real BGE embeddings, full production path, synthetic dataset | Measured (below) |
| **2. Answer and citation behaviour** | Deterministic tests with the offline fake provider | Tested (below) |
| **3. Real LLM answer quality** (correctness, hallucination rate) | Needs an authorized real model | **Not validated** |

## 1. Retrieval evaluation

### Dataset

[`evals/datasets/rag_retrieval_v1.json`](../evals/datasets/rag_retrieval_v1.json): invented
companies, people and figures only.

- **Two workspaces.** `northwind` has 13 documents and `globex` has 2.
- **Document states:** `ready`, `deleted`, `pending` (never ingested), and `failed` (the vectors
  were written, then the ingestion failed).
- **37 questions in 7 categories:**
  - `single` (16)
  - `multi_chunk` (4): the evidence spans different chunks
  - `distractor` (3): a similar but wrong document exists
  - `no_evidence` (6), including an on-topic weak-evidence case
  - `cross_tenant` (3)
  - `document_state` (3): the only relevant document is deleted, pending or failed
  - `injection` (2): instruction-like text inside a source
- **Ground truth is phrase based.** An evidence item `{doc, contains}` is satisfied by any
  retrieved chunk of that document containing the phrase, so it survives chunk-boundary changes.
- **Per-question restrictions.** `forbidden` lists documents that must never be retrieved for that
  question: deleted, pending or failed documents, and other workspaces'.
- **Validated on load:** unknown documents, phrases missing from their document, wrong workspaces
  and duplicate ids are refused. Unit tests also check that every phrase lies inside one
  production chunk, and that every multi-chunk question really needs at least two chunks.

### Running it

```bash
cd backend
# A verified model cache (checks all pinned SHA-256 digests; nothing is downloaded):
uv run nexus embedding-model verify --cache-dir /abs/path/to/cache
NEXUS_RAG_EVAL_CACHE=/abs/path/to/cache uv run pytest tests/integration/test_rag_eval.py -q
```

- **Requires Docker.** It uses the integration-test containers (PostgreSQL, Qdrant, RabbitMQ,
  Redis, SeaweedFS). Production data is never touched.
- **Without `NEXUS_RAG_EVAL_CACHE`** the test is skipped.
- **Output:** `evals/results/rag_retrieval_v1.json` (machine readable, per question and aggregate)
  and `.md` (summary). `NEXUS_RAG_EVAL_OUTPUT` changes the directory.
- **What it does:**
  1. Creates both workspaces through the API.
  2. Uploads every document through `POST /v1/documents`.
  3. Lets the in-process worker ingest each one with the real embedder.
  4. Puts each document in its dataset state.
  5. Asks every question through `POST /v1/rag/query` (`mode=retrieve`, `limit=10`,
     `NEXUS_RAG_MIN_SCORE=0`), as a member of the question's workspace.
- **No question is skipped.** The run fails on:
  - any errored question;
  - any isolation or document-state violation;
  - any citation whose offsets or excerpt don't match the canonical document text;
  - a metric below its regression floor (Hit@5 ≥ 0.95, Recall@5 ≥ 0.90, MRR ≥ 0.85);
  - score drift outside the measured bounds (weakest best-relevant score ≥ 0.55, strongest
    unanswerable top score ≤ 0.70).

### Metrics

| Metric | Definition (per answerable question, then averaged) |
|---|---|
| Recall@K | Evidence items covered by a relevant chunk in the top K ÷ number of evidence items |
| Precision@K | Relevant chunks in the top K ÷ K (a short list is not rewarded) |
| Hit rate@K | 1 if the top K contain a relevant chunk |
| MRR | Mean of 1 / rank of the first relevant chunk (0 if none) |
| Violation | A chunk from a forbidden document or another workspace (must be 0) |

Unanswerable questions have no recall or precision. They are judged by their top score and by
whether a threshold would leave them empty.

### Results (measured)

- **Run:** 2026-11-25, Windows 11 workstation, Python 3.12.10.
- **Model:** `BAAI/bge-small-en-v1.5`, pinned revision `aa8f8b06`, files verified by SHA-256.
- **Path:** full production retrieval.
- **Repeatability:** two consecutive runs gave identical aggregates.
- **Full output:** [evals/results/rag_retrieval_v1.md](../evals/results/rag_retrieval_v1.md).

| Answerable (27) | @1 | @3 | @5 | @10 |
|---|---|---|---|---|
| Recall | 0.815 | 1.000 | 1.000 | 1.000 |
| Precision | 0.889 | 0.383 | 0.230 | 0.115 |
| Hit rate | 0.889 | 1.000 | 1.000 | 1.000 |

MRR **0.944**. Errors 0, isolation or state violations 0, citation offset errors 0.

**By category:**

| Category | Hit@1 | Hit@5 | MRR |
|---|---|---|---|
| single (16) | 0.938 | 1.000 | 0.969 |
| multi_chunk (4) | 1.000 | 1.000 (recall 1.000) | 1.000 |
| distractor (3) | 0.667 | 1.000 | 0.833 |
| cross_tenant (2 answerable) | 1.000 | 1.000 | 1.000 |
| injection (2) | 0.500 | 1.000 | 0.750 |

**Where rank 1 was wrong (relevant at rank 2):**
- **s01, "current per diem":** the superseded 2023 policy (0.8805) outranked the current 2026 one
  (0.8745). Embeddings do not understand "current" or "superseded"; both are returned, and the
  answer step must use the document text to tell them apart.
- **d03, alert after the certificate problem:** the audit report ranked first.
- **i02, "is business class always allowed?":** the 2023 policy ranked first. The injection note
  ranked third, below the real policy.

**Isolation and document states:**
- `northwind` never received a `globex` document, and the reverse never happened.
- Deleted, pending and failed documents never appeared, including the failed document whose
  vectors exist in Qdrant.

### Score distributions and the threshold decision

| Set | n | min | median | max |
|---|---|---|---|---|
| Relevant chunks | 31 | 0.553 | 0.746 | 0.934 |
| Irrelevant chunks | 302 | 0.359 | 0.523 | 0.880 |
| Best relevant score per answerable question | 27 | 0.600 | 0.747 | 0.934 |
| Top score per unanswerable question | 10 | 0.443 | 0.533 | 0.614 |

| min score | Answerable hit@10 | Answerable losing all evidence | Unanswerable left empty | Irrelevant chunks kept |
|---|---|---|---|---|
| 0.00 (current) | 1.000 | 0 | 0/10 | 302 |
| 0.50 | 1.000 | 0 | 2/10 | 195 |
| 0.55 | 1.000 | 0 | 7/10 | 104 |
| 0.60 | 0.963 | 1 | 9/10 | 31 |
| 0.65 | 0.889 | 3 | 10/10 | 10 |

**Decision: `NEXUS_RAG_MIN_SCORE` stays at 0 (no filter).** The distributions overlap, so no
threshold is defensible:

1. **No threshold separates answerable from unanswerable questions.** The weakest answerable
   question's best relevant chunk scores 0.600 (s11). The strongest unanswerable question scores
   0.614 (x01: its only relevant document was deleted, and an unrelated handbook chunk matched).
2. **The lowest threshold that loses no evidence is about 0.55, with a margin of 0.003.** The
   second evidence chunk of m03 scores 0.553. Any real document scoring slightly lower would
   lose its evidence silently.
3. **The dataset favours high scores.** It has 37 short questions over short, single-topic
   documents. Real chunks are about 1,200 characters and mix topics, which usually lowers
   similarity, so a threshold tuned here would likely drop real evidence.

Weak and no-evidence questions are instead handled by:
- the answer prompt's `INSUFFICIENT_EVIDENCE` rule;
- citations, which let a reader check the sources;
- regression bounds in the evaluation;
- an HTTP-level test proving that a configured threshold turns weak matches into `no_evidence`
  without calling the model.

**Evidence needed before enabling a threshold:**
- at least a few hundred questions over real, representative documents (with permission);
- realistic chunk lengths;
- labelled unanswerable questions in the same domain;
- a threshold chosen for a stated target (for example 99 % of answerable questions keep their
  evidence), confirmed on a held-out split.

## 2. Answer, citation and grounding behaviour (deterministic)

These use the offline fake provider (scripted answers) and the real API, PostgreSQL, Qdrant,
RabbitMQ and S3 (`tests/integration/test_rag_api.py`, 42 tests; `tests/unit/test_rag_units.py`,
27 tests). They prove what Nexus does with an answer; they say **nothing** about how good a real
model's answers are.

| Behaviour | Tested |
|---|---|
| Citation format `[S1]`, labels only for sent sources, unknown labels (`[S9]`) ignored | ✓ |
| Multi-source answers flag every cited source | ✓ |
| Exact offsets and excerpts equal the canonical (normalized) document text | ✓ (also in every evaluation run) |
| An answer without citations is returned with no source marked `cited` (visible as ungrounded) | ✓ |
| `INSUFFICIENT_EVIDENCE` answers become `insufficient_evidence` | ✓ |
| No evidence ⇒ `no_evidence`, the model is never called | ✓ |
| Weak matches below `NEXUS_RAG_MIN_SCORE` ⇒ `no_evidence`, no model call | ✓ |
| Prompt injection: document tags are neutralized, exactly N source elements, system rules first, no tools | ✓ |
| External route in a local-only workspace: nothing sent, no usage row, retrieval-only answer | ✓ |
| External route with opt-in: through the gateway, usage recorded | ✓ |
| Gateway failures (502, 504, 429): returned as is, one upstream request, no fallback | ✓ |

## 3. Reliability

Covered by tests:
- **Concurrency:** 40 concurrent queries from two workspaces never cross (8 threads).
- **Large documents:** a document of more than 100 chunks stays within a 2,500-character context
  budget, using whole chunks with exact offsets.
- **Empty and weak results.**
- **Missing or altered model cache:** 503 `embedding_model_unavailable`, nothing downloaded; the
  ingest-worker refuses to start.
- **Configuration mistakes:** a worker misconfigured with embedding settings is refused, and the
  fake embedder is refused in staging and production.
- **Provider timeouts and gateway errors.**
- **Deleted documents:** invisible immediately.
- **Graceful shutdown:** the ingest-worker closes the connections of finished task threads
  (`AsyncRunner.close_finished_threads`, unit test plus a container check).

No implementation change was needed for reliability in G2.5. Nothing measured pointed at a
problem.

## 4. Performance (measured on the workstation only)

**Setup:** isolated Compose project, image `nexus-backend:g25`, Docker Desktop on WSL2, Intel
i9-12900K workstation. Memory and CPU come from `docker stats`, sampled about once a second, so
short peaks can be missed. 100 % CPU means one core.

| | api | ingest-worker |
|---|---|---|
| Idle | 170 MiB | 143 MiB |
| Model loaded | 345 MiB | 339 MiB |
| Peak under load | 370 MiB (200 queries, 8 concurrent) | 448 MiB (184-chunk document) |
| Limit | 512m | 768m |
| Peak CPU | 460 % | 400 % (4 ONNX threads) |

- **Queries:** a single retrieval query took 16–23 ms over HTTP (the first, with the model load,
  177 ms). With 8 concurrent: median 75 ms, p95 96 ms, max 112 ms.
- **Ingestion:** a small document was ready in 0.5–2.6 s, including the queue. A 184-chunk
  document took 5.1 s, about 36 chunks per second including storage and the queue.
- **Whole stack after load:** 2,163 MiB across 9 containers. Qdrant was the largest at 510 MiB,
  and it has no memory limit.

## 5. Security scan

**How:** Trivy 0.56.1 (the `aquasec/trivy:0.56.1` image already present locally; vulnerability
database downloaded at scan time) against an exported tar of the backend image. Scanned for
vulnerabilities only, at critical, high and medium severity.

```bash
docker save nexus-backend:<tag> -o image.tar
docker run --rm -v "$PWD:/work" aquasec/trivy:0.56.1 image --input /work/image.tar \
  --scanners vuln --severity CRITICAL,HIGH,MEDIUM --format json --output /work/report.json
```

**Findings** (image `g24` → `g25`):

| Target | Critical | High | Medium | Fix available |
|---|---|---|---|---|
| Debian 12.15 base packages | 2 | 99 | 148 | **none** (Debian has no fixed version) |
| Python packages in the image | 0 | 0 | 5 → **0** | the 5 were in the base image's unused pip |

- **Application dependencies are clean.** FastEmbed, ONNX Runtime, tokenizers, Pillow, numpy and
  the rest had **no** critical, high or medium findings.
- **Actionable, fixed:** the five medium findings were in the base image's own `pip` 25.0.1
  (`/usr/local`), which the application never uses (it runs from `/opt/venv`, which has no pip).
  The Dockerfile now uninstalls it; the rescan of `g25` shows 0 Python findings, and the CLI still
  runs.
- **Not actionable now: Debian base packages.**
  - The two critical findings are `CVE-2025-7458` (sqlite3) and `CVE-2023-45853` (zlib minizip;
    Debian ships zlib without minizip and treats it as not affecting the package).
  - Many high findings are in `krb5`, `util-linux`, `ncurses`, `pam` and `systemd` libraries. The
    application doesn't call them directly, and mount or kadmin code paths are unreachable in a
    read-only, non-root container.
  - None of this is verified exploit by exploit. Track Debian security updates (rebuild
    regularly), or consider a smaller base image later.
- **CI's Trivy step** (`ignore-unfixed`, critical and high only) would pass on this image, because
  no finding has a fix.

A completed scan does not make the image secure. It is one input among several (code review,
dependency pinning, isolation, least privilege).

## 6. Laptop validation: pending

The target laptop (Dell Inspiron 15 5518, i5-11320H with 4 cores and 8 threads, 8 GB RAM, Kubuntu)
is **not available in this environment**, so nothing here was measured on it.

**Expectations to check there (estimates, not measurements):**
- **Memory:** the measured workstation stack uses about 2.2 GB of container memory after load,
  which suggests 8 GB is workable if little else runs.
- **CPU:** the api and ingest-worker each use 4 ONNX threads, so on 8 hardware threads they
  compete when both are busy, and latency should be higher than on the workstation.

**To run on the laptop:**
1. `--profile models run --rm embedding-model-pull`.
2. `--profile app up -d`.
3. Run a smoke and load script like the one used here.
4. Record `docker stats`, `free -m` and query latency.

## 7. Real LLM answer quality: not validated (see [rag-answer-quality.md](rag-answer-quality.md))

No real model was called: external inference was not authorized and no local LLM is configured.
Answer correctness, faithfulness to citations, hallucination rate and real-world
prompt-injection resistance are therefore **unmeasured**. Validating them needs an authorized
model (local, or an external provider with the workspace opt-in) and a labelled answer set built on
this retrieval dataset.
