# Document question answering (`/v1/rag/query`)

Ask a question about your workspace's documents and get an answer grounded in them, with citations
to the exact text used. Measured retrieval quality and known limits: [rag-evaluation.md](rag-evaluation.md). Task G2.4; design in [ADR-0027](adr/0027-grounded-document-question-answering.md).

## Workflow

1. Upload a `.txt` or `.md` file: `POST /v1/documents?filename=plan.md` (see [documents.md](documents.md)).
2. The ingest-worker chunks it and embeds it with the local model `BAAI/bge-small-en-v1.5`
   ([ADR-0026](adr/0026-local-cpu-embeddings-fastembed.md)). Poll `GET /v1/documents/{id}` until
   `ingestion.status` is `ready`.
3. Ask: `POST /v1/rag/query`.

**How a question is answered (G3.5, reworked in the G3.5 follow-up).**

- **First search.** The question is embedded and the `limit` closest passages are returned, best
  first. Nothing below ever replaces or reorders them.
- **Linked passages (at most three more).** A response can therefore hold up to `limit + 3`
  passages; each says how it was found (`hop`, `found_by`).
  - *Exact terms* (`NEXUS_RAG_LEXICAL`): PostgreSQL full-text search looks for the question's
    words. One passage is added when it comes from a document not yet present and holds most of
    the question's rare words, clearly more than any passage already found. This reaches names and
    identifiers in long lists ("the battery swap station is Project Saltmarsh"), which a sentence
    embedding under-weights.
  - *Second hop* (`NEXUS_RAG_SECOND_HOP`): one more search with the *bridging sentence* (the
    sentence of the best passage sharing most words with the question), so "who approves
    overtime?" → "the depot manager" → "the depot manager is Ana Ruiz" can reach both documents.
    Its passages are added only from new documents and only when they match the bridging sentence
    about as strongly as the best first passage matches the question.
- **Prompt profile.** The wording depends on the model route, never on a model's name:
  `standard` (`rag-prompt-v5`, the default) for every route, and `chained` (`rag-prompt-v6`) for
  routes the operator declares with `evidence_chaining = true`. The chained profile also asks the
  model to connect facts from two sources, citing both, and to correct or question an
  assumption the sources contradict or don't support. Measured: it helps a 14B model and lowers a
  3B model's results, so it is opt-in per route.

Answer validation also reports any sentence that repeats a term from the question that no source
contains (a *premise echo*), cited or not, unless the sentence denies it; these appear in
`answer.unsupported_sentences` like any other unsupported sentence. The response format is
unchanged.

## Request

Session (`Authorization: Bearer …`) or API key (`X-API-Key: …`).

```http
POST /v1/rag/query
Content-Type: application/json

{"question": "When does the launch move?", "limit": 5}
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `question` | string, 1–2000 characters | required | Natural-language question. Not blank, no NUL. |
| `limit` | integer 1–10 | `5` | Passages the first search returns. Up to three linked passages may follow them (see above). |
| `mode` | `answer` \| `retrieve` | `answer` | `retrieve` returns excerpts and citations without calling a model. |
| `model` | gateway alias | `NEXUS_RAG_MODEL_ALIAS` | An alias from the operator's models file. |

Unknown fields are refused (422): there is no way to pass a tenant, document ids, chunk ids or
vector filters. The scope is always the caller's workspace.

**Permissions:** `documents:read`; `mode = answer` also needs `chat:use` (every built-in role has
both). Denials are 403 and audited.

## Response

```json
{
  "request_id": "6f0c…",
  "answer": {
    "status": "answered",
    "text": "The launch moves to the ninth of March [S1].",
    "reason": null,
    "generation": {
      "id": "0193…", "model": "fast", "provider": "groq", "provider_model": "…",
      "external": true, "finish_reason": "stop",
      "usage": {"input_tokens": 412, "output_tokens": 14, "total_tokens": 426,
                "source": "provider_reported"},
      "latency_ms": 640
    }
  },
  "citations": [
    {
      "label": "S1",
      "document_id": "0193…", "filename": "plan.md", "document_url": "/v1/documents/0193…",
      "chunk_id": "6c1e…", "chunk_index": 0, "char_start": 0, "char_end": 1187,
      "excerpt": "## Launch\n\nThe product launch moves to the ninth of March…",
      "score": 0.71, "cited": true
    }
  ],
  "retrieval": {"embedding_model": "fastembed/BAAI/bge-small-en-v1.5", "limit": 5,
                "candidates": 5, "used": 3}
}
```

`Cache-Control: no-store`. `generation` is the gateway's record of the model call (its `id` is the
usage event id); it is `null` when no model was called.

**Choosing the model (G2.12, ADR-0034).** Without `model`, the configured default answers
(`NEXUS_RAG_MODEL_ALIAS`, a standard route such as `llama3.2:3b`). `"model": "quality"` selects
the opt-in quality route (for example `qwen3:14b`), but only in a workspace with
`quality_models_enabled: true`; otherwise the answer is 403 `quality_models_not_enabled`, never a
silent answer from the default. Expect about 13–15 s per answer on CPU (G2.11).

**Trust fields (G2.8, [rag-trust.md](rag-trust.md)):**
- `citations[].flags`: `instructions_withheld` means instruction-like sentences in that source
  were not shown to the model. `superseded` means the source calls itself an old version. The
  stored text and the excerpt are unchanged.
- `answer.unsupported_sentences`: cited sentences that their cited sources do not support
  (mostly absent words, or a negation the source lacks). These are warnings to check; the
  answer text is not modified.
- `citations[].document_trust` (G2.10): the document's ingestion-time trust level. `clean`,
  `flagged` (instruction-like text found, not reviewed), `approved` (a reviewer accepted it) or
  `unscreened` (ingested before G2.10). Quarantined documents are never retrieved or cited. See
  [documents.md](documents.md).

### `answer.status`

| Status | `reason` | Meaning |
|---|---|---|
| `answered` | – | The model answered from the sources. Citations it referenced have `cited: true`. |
| `insufficient_evidence` | – | The model reported that the sources do not answer the question; `text` may say what is missing. |
| `no_evidence` | `no_relevant_documents` | Nothing was retrieved (no ready documents, or all below `NEXUS_RAG_MIN_SCORE`). No model call. |
| `not_generated` | `retrieval_only` | `mode = retrieve`. |
| `not_generated` | `no_model_configured` | No `model` in the request and no `NEXUS_RAG_MODEL_ALIAS`. |
| `not_generated` | `external_inference_disabled` | The alias is an external provider and the workspace is local-only. Nothing was sent; you get the excerpts and citations only. |

### Citations

- `char_start`/`char_end` index the document's **normalized** text (leading BOM removed, line
  endings `\n`); the chunk is exactly `text[char_start:char_end]`.
- `excerpt` is the first 300 characters of that chunk.
- Only chunks that were sent to the model are listed (whole chunks, best first, within
  `NEXUS_RAG_CONTEXT_MAX_CHARS`). Labels `S1`, `S2`, … match the `[S1]` markers in `text`.
- There are no page numbers: text documents have none, and none are invented.

## Privacy

- External routes (groq, gemini) are used only if an owner or admin has set
  `external_inference_enabled` to `true` (`PATCH /v1/tenant`). Otherwise neither the question nor
  any document text leaves the deployment, and the response is retrieval-only (above).
- Answers go through the LLM gateway: the same alias rules, deadline (60 s), concurrency limit,
  usage recording and the single retry when nothing was sent. No other provider or model is tried.
- Logs carry counts and states only (`rag_query`), never the question, document text, prompt or
  answer.
- Document text is untrusted: tags inside documents are neutralized, instruction-like sentences
  are withheld from the model (and flagged on the citation), and cited sentences are checked
  against their sources (G2.8). This reduces prompt injection but cannot rule it out: a false
  claim written as a plain statement is not detected. Check answers against their citations.

## Errors

`application/problem+json` with a stable `code`.

| Status | `code` | Meaning |
|---|---|---|
| 401 / 403 | – | Not authenticated, or a permission is missing (audited) |
| 422 | – | Invalid request (blank or too long question, limit out of range, unknown field, bad alias) |
| 404 | `model_not_found` | Unknown model alias |
| 503 | `retrieval_not_configured` | This api has no embedder or vector store configured |
| 503 | `embedding_model_unavailable` | The model cache is missing or altered: run the model download job |
| 503 | `embedding_failed` | The question could not be embedded |
| 503 | `vector_store_unavailable` | Qdrant is unreachable |
| 502 | `retrieval_failed` | Qdrant refused the search |
| 429 / 502 / 503 / 504 / 500 | gateway codes | `provider_rate_limited`, `provider_error`, `provider_unreachable`, `provider_not_configured`, `gateway_saturated`, `provider_timeout`, `usage_recording_failed` (see [llm-gateway.md](llm-gateway.md)) |

## Configuration (api)

| Variable | Default | Meaning |
|---|---|---|
| `NEXUS_RAG_MODEL_ALIAS` | unset | Alias used for answers when the request names none. Unset = retrieval only. |
| `NEXUS_RAG_CONTEXT_MAX_CHARS` | `12000` | Chunk text sent per question (2,000–48,000). |
| `NEXUS_RAG_MAX_OUTPUT_TOKENS` | `512` | Requested answer cap (the route's cap still applies). |
| `NEXUS_RAG_TEMPERATURE` | unset | Answer temperature, only for routes that accept one (0 for repeatable answers). |
| `NEXUS_RAG_MIN_SCORE` | `0` | Minimum cosine score; 0 = no filter (see [rag-evaluation.md](rag-evaluation.md) for why). |
| `NEXUS_RAG_SECOND_HOP` | `true` | The second, bridging-sentence search; its passages are added after the first search's (never in place of them). `false` turns it off. |
| `NEXUS_RAG_LEXICAL` | `true` | Exact-term search in PostgreSQL (migration 0019) for the question and for the second hop. `false` restores vector search only. |

Plus `NEXUS_EMBEDDING_PROVIDER` / `NEXUS_EMBEDDING_CACHE_DIR` and the gateway's
`NEXUS_LLM_MODELS_FILE` and provider keys (see [configuration.md](configuration.md)).

## Local development and deployment

1. Fill the model cache once (Linux, needs network):
   `docker compose -f deploy/compose/docker-compose.yml --env-file .env --profile models run --rm embedding-model-pull`
2. Start the stack: `... --profile app up -d --build`. The ingest-worker refuses to start until
   step 1 has succeeded; uploads wait in the queue meanwhile.
3. Retrieval works with no further setting. For generated answers, add a models file with
   `deploy/compose/rag.override.example.yml` (and, for an external route, its key and the
   workspace's opt-in).
4. **Local answers with Ollama (G2.7, ADR-0030).**
   - **Download:** `-f deploy/compose/ollama.override.yml --profile llm-models run --rm ollama-model-pull` fetches `llama3.2:3b` (about 2 GB) and verifies its digest.
   - **Start:** add `-f deploy/compose/ollama.override.yml` when starting the stack.
   - **Route:** in the models file:

     ```toml
     [[models]]
     alias = "local"
     provider = "ollama"
     model = "llama3.2:3b"
     max_output_tokens = 512
     temperature = true
     ```

   - **Privacy:** Ollama runs on an internal network with no route out. Local routes need no external-inference opt-in, and a failure never falls back to an external provider.
   - **Expectations:** quality, resources and limits are in [rag-answer-quality.md](rag-answer-quality.md). Answers are useful drafts, and the model can repeat instructions planted in documents.

## Conversations (Phase 3, ADR-0042)

`/v1/conversations` saves questions and answers per user. Each question in a conversation is
answered exactly as `POST /v1/rag/query` answers it (retrieval on the question alone, the same
prompt profile, parsing and validation), with the conversation's earlier answered turns given to
the model as history (newest first, at most 6 turns and 6,000 characters).

| Endpoint | What it does |
|---|---|
| `POST /v1/conversations` `{"title"?}` | Create (title defaults to "New conversation"; the first question becomes the title) |
| `GET /v1/conversations?limit&cursor` | The caller's own conversations, most recently active first |
| `GET /v1/conversations/{id}` | One conversation with its messages in order |
| `PATCH /v1/conversations/{id}` `{"title"}` | Rename |
| `DELETE /v1/conversations/{id}` | Delete (soft, final; audited) |
| `POST /v1/conversations/{id}/messages` `{"question", "limit"?, "model"?}` | Ask. JSON answer, or Server-Sent Events with `Accept: text/event-stream` (`question`, `delta`…, `answer` or `error`) |

User sessions only (`chat:use` and `documents:read`); nobody else can read a conversation, not even
an owner. One answer at a time per conversation (409 `answer_in_progress`). A disconnected stream
stops the model and stores the answer as `cancelled`. Stored citations keep ids, offsets, file
name, score and trust, not passage text.
