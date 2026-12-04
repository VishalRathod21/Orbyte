# Nexus AI — Implementation Plan & System Architecture

> Status: **v1.3 — M0 complete (commit `fcba74a`); M1 design approved (§18), implementation pending approval of the revised plan.** v1.2 amended decision #7 (SeaweedFS instead of MinIO, ADR-0007). v1.3 adds the binding M1 design in §18 (ADR-0011/0012/0013).

---

## 0.1 Final Decisions (approved 2026-11-21)

| # | Area | Decision | Architectural consequence |
|---|---|---|---|
| 1 | LLM providers | **OpenAI primary, Anthropic secondary, Ollama optional (local dev/test only).** Provider abstraction so new providers are config + a thin adapter. | Default routing chain `openai → anthropic`. Anthropic has **no embeddings API**, so embeddings cannot fall back to it (see §6.2, §8). Ollama never in production routing policies. |
| 2 | LLM observability | **Langfuse Cloud**, keys in env vars, no self-hosting. | No ClickHouse/S3/Langfuse containers. Prompt/completion content leaves our infra → mandatory redaction + per-tenant content opt-out (§7 risk 9). |
| 3 | Deployment | **Docker Compose** for dev and initial deployment; app designed to be **Kubernetes-compatible**; K8s out of MVP scope. | 12-factor rules in §12.1 (stateless processes, env config, probes, graceful shutdown, migrations as a one-off job, no local disk state). |
| 4 | Frontend | **Minimal but functional Next.js admin console**: organization management, documents, agents, approvals, usage, observability. | Backend/API depth prioritized; console consumes public API only. Observability screen = summary from API + deep links to Grafana/Langfuse (no custom charting engine). |
| 5 | Embeddings | **OpenAI `text-embedding-3-small`, 1536 dimensions.** Embedding model metadata stored; future index migrations supported. | `embedding_spaces` registry + per-chunk `embedding_space_id` (§4.2). Ollama embedding models (e.g., 768-d) are **not** used for indexing; offline tests use a deterministic fake 1536-d embedder. |
| 6 | Auth | **JWT + RBAC in core scope.** Google & Microsoft (Entra ID) SSO are stretch goals. | Identity schema leaves room for `identity_providers` / external identities; no SSO code in MVP. |
| 7 | File storage | ~~MinIO~~ **SeaweedFS for local dev** (amended 2026-11-21: official MinIO images are no longer publicly pullable; approved replacement); S3-compatible storage abstraction; object storage separate from PostgreSQL. | `ObjectStorage` interface (§6.7); Postgres stores only object keys + metadata, never file bytes. Application code is unaffected by the swap (generic S3 API). See ADR-0007. |

---

## 0. Guiding Principles

1. **Modular monolith first.** One deployable backend codebase with strict internal module boundaries. Two process types from the same image: `api` (FastAPI) and `worker` (Celery). Modules can be extracted into services later *if* scaling data proves it necessary.
2. **Postgres is the system of record for everything durable** — relational data, vectors (pgvector), full-text search, agent checkpoints, usage ledger, audit log. One database to back up, secure and reason about.
3. **Tenant isolation is enforced in the database, not just the application** (Row-Level Security as a second line of defence).
4. **Every LLM call goes through one gateway.** No module talks to a provider SDK directly. This is what makes routing, fallback, cost tracking, caching, guardrails and tracing possible.
5. **Everything long-running is resumable.** Ingestion and agent runs are persisted state machines, not in-memory loops.
6. **Measure before optimizing.** Evals and benchmarks are part of the platform from early milestones, not an afterthought.
7. **Boring where possible, novel only where it's the point.** The interesting engineering is in retrieval, the gateway, and agent durability — not in building custom infra.

---

## 1. Technology Choices — What Problem Each Solves

| Technology | Why we need it / engineering problem solved | What we are *not* doing |
|---|---|---|
| **Python 3.12 + FastAPI** | The AI ecosystem (LangGraph, LiteLLM, MCP SDK, eval libs) is Python-first. FastAPI gives async I/O (critical: LLM calls are slow, network-bound), Pydantic validation, auto-generated OpenAPI contracts, and native SSE/streaming. | Not Django (sync-first ORM, heavier). |
| **SQLAlchemy 2.0 (async) + asyncpg + Alembic** | Typed ORM with explicit sessions (needed to set per-transaction tenant context for RLS). Alembic gives versioned, reviewable schema migrations. | |
| **PostgreSQL 16** | ACID system of record. Supports RLS for tenant isolation, JSONB for flexible metadata, `tsvector` full-text search (the lexical half of hybrid retrieval), and is what LangGraph's durable checkpointer uses. | |
| **pgvector (≥0.8)** | Vector similarity search co-located with relational data → a single query can apply tenant filter + ACL filter + vector search + keyword search in one transaction. Avoids dual-write consistency problems of a separate vector DB. v0.8 *iterative index scans* fix the classic "HNSW + WHERE filter returns too few rows" recall problem in multi-tenant setups. | No Pinecone/Weaviate/Qdrant until we have >~10–50M chunks or measured latency problems. |
| **Redis** | Low-latency ephemeral state: response/embedding cache, semantic cache, rate limiting (token buckets), circuit-breaker state for providers, distributed locks, SSE fan-out (pub/sub) for streaming run events to clients, Celery result backend. | Not a source of truth — losing Redis must never lose data. |
| **RabbitMQ** | Durable Celery broker. Provides real per-message acknowledgements (`acks_late`), redelivery on worker crash, dead-letter exchanges, and priority queues. These guarantees matter because tasks here are expensive (LLM tokens = money) and long-running (agent runs, ingestion of large files). | Redis-as-broker is simpler but has weaker delivery guarantees with long tasks (visibility-timeout redelivery causes duplicate execution). No Kafka — we don't need log replay/streaming analytics. |
| **Celery** | Mature task runner for async work: document ingestion, embedding batches, agent run execution, eval runs, scheduled jobs (Celery beat: budget resets, stale-run reaper). Retries, rate limits, routing to dedicated queues. | No Temporal (excellent, but another stateful cluster; LangGraph checkpoints + Celery cover our durability needs). |
| **SeaweedFS (dev) / Amazon S3 (prod-ready)** | Durable storage for uploaded originals and large artifacts. Keeps multi-MB binaries out of Postgres (smaller backups, no TOAST bloat, no DB I/O spent on blobs), supports presigned URLs and lifecycle rules. SeaweedFS speaks the S3 API, so the same code runs against S3 by changing endpoint/credentials. | No file bytes in Postgres; no per-tenant buckets (prefix-per-tenant instead). |
| **LiteLLM (as a library)** | Unified interface across providers — we enable **OpenAI (primary), Anthropic (secondary), Ollama (dev/test only)**; others are a config change. Normalizes request/response formats, streaming, tool-calling and token usage; ships a model price map for cost calculation; its `Router` supports fallbacks and retries. | We embed it **inside our own gateway module** rather than running the LiteLLM Proxy server, because our gateway needs tenant-aware policy (budgets, RBAC, per-tenant keys, guardrails, our own usage ledger). One less service to operate. |
| **LangGraph** | Agent orchestration as an explicit state graph (nodes, edges, conditional routing) instead of opaque agent loops. Gives us: **checkpointing** to Postgres after every step (durable execution, crash recovery, time-travel debugging), first-class **`interrupt()`** for human-in-the-loop approvals, and deterministic, testable control flow. | No CrewAI/AutoGen-style free-form multi-agent chat — harder to reason about, test and secure. |
| **MCP (Model Context Protocol)** | Standard protocol for connecting agents to tools/data sources. Lets tenants plug in existing MCP servers (GitHub, Jira, Slack, internal APIs) without us writing bespoke integrations. Nexus acts as an **MCP client** (and later optionally exposes its own RAG as an MCP server). | Tenants may only register **remote** (Streamable HTTP) MCP servers; `stdio` servers (arbitrary process execution) are admin-only and sandboxed. |
| **Next.js (React, TypeScript)** | Admin/operator console: tenants, documents, chat, agent runs timeline, approvals inbox, cost dashboards, eval results. App Router + server components; typed API client generated from OpenAPI. | Frontend is a client of the public API only — no direct DB access, no business logic. |
| **OpenTelemetry** | Vendor-neutral distributed tracing + metrics. One trace spans HTTP request → Celery task → LangGraph node → LLM call → DB query. Needed to debug latency and failures across async boundaries. | |
| **Langfuse Cloud** | LLM-specific observability: prompts, completions, token usage, cost, latency per generation, eval scores, prompt versioning. OTel tells us *where time went*; Langfuse tells us *what the model saw and said*. Keys via env (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST`). Export is async/batched and **optional** — the platform runs fully with Langfuse disabled (CI, offline dev). | **Not self-hosted** (v3 needs ClickHouse + S3 + Redis). |
| **Prometheus + Grafana (+ Tempo for traces)** | Time-series operational metrics and alerting: request rate/errors/latency (RED), queue depth, worker saturation, cache hit ratio, provider error rates, cost per tenant per hour. Grafana dashboards-as-code; Tempo stores OTel traces and is queried from Grafana (one UI). Runs in an **opt-in compose profile**, not by default. | No Jaeger + Tempo both; no Loki in MVP (JSON logs to stdout are enough). |
| **Docker + Docker Compose** | Reproducible local and single-host deployment of the whole stack. Multi-stage images, non-root users, **compose profiles** so only needed services start (§12.2). | No Kubernetes in MVP, but the app follows K8s-compatible rules (§12.1); Helm chart is a stretch goal. |
| **GitHub Actions** | CI/CD: lint, type-check, tests (with service containers), eval regression gate, image build, vulnerability scan, deploy. | |
| **Tooling**: `uv`, Ruff, mypy (strict), pytest, Testcontainers, import-linter, pre-commit | Fast reproducible dependency management, consistent style, static typing, real-infrastructure integration tests, and **mechanical enforcement of module boundaries**. | |

---

## 2. System Architecture

### 2.1 Deployment view

```
                        ┌──────────────────────────┐
                        │  Next.js Console (web)   │
                        └────────────┬─────────────┘
                                     │ HTTPS (REST + SSE)
                ┌────────────────────▼─────────────────────┐
  API clients ─►│            nexus-api  (FastAPI)          │
  (API keys)    │  ┌────────────────────────────────────┐  │
                │  │ middleware: auth · tenant ctx ·     │  │
                │  │ rate limit · request id · OTel      │  │
                │  ├────────────────────────────────────┤  │
                │  │ identity │ knowledge │ gateway │    │  │
                │  │ agents   │ tools     │ guardrails│  │  │
                │  │ evals    │ usage     │ audit     │  │  │
                │  └────────────────────────────────────┘  │
                └───┬───────────┬──────────────┬───────────┘
                    │           │              │ publish tasks
        ┌───────────▼──┐  ┌─────▼─────┐  ┌─────▼──────┐  ┌──────────────┐
        │ PostgreSQL   │  │  Redis    │  │ RabbitMQ   │  │ SeaweedFS/S3 │
        │ + pgvector   │  │ cache/RL/ │  │ (broker,   │  │ (originals,  │
        │ + RLS        │  │ pubsub    │  │  DLQ)      │  │  artifacts)  │
        └───────▲──────┘  └─────▲─────┘  └─────┬──────┘  └──────▲───────┘
                │               │              │ consume        │
                │        ┌──────┴──────────────▼───────┐        │
                └────────┤  nexus-worker (Celery)      ├────────┘
                         │  queues: ingest · agents ·  │
                         │  evals · default            │
                         └──────┬──────────────────────┘
                                │  (all LLM traffic via gateway module)
              ┌─────────────────▼─────────────────┐       ┌───────────────────┐
              │ LLM providers                     │       │ Remote MCP servers│
              │ OpenAI (primary: chat+embeddings) │       │ (tenant-registered)│
              │ Anthropic (secondary: chat only)  │       └───────────────────┘
              │ Ollama (dev/test only, optional)  │
              └───────────────────────────────────┘

  Observability (opt-in profile):
        api/worker ──OTLP──► OTel Collector ──► Tempo (traces) ─┐
                                            └─► Prometheus ─────┴─► Grafana
        gateway ──HTTPS (async batch, redacted)──► Langfuse Cloud
```

**Process types (same Docker image, different entrypoints):**
- `api` — stateless, horizontally scalable. Handles sync requests, short LLM calls, and SSE streaming.
- `worker` — Celery workers. One container consuming all queues in dev; separate per-queue deployments in production so a burst of ingestion can't starve agent runs.
- `beat` — exactly one Celery beat scheduler (periodic jobs). Must be a singleton (K8s: `replicas: 1` Deployment).
- `web` — Next.js admin console.

### 2.2 Module (bounded context) responsibilities

All modules live in `backend/src/nexus/modules/<name>/`. Each exposes a **public service interface** (`service.py`) and owns its tables. Other modules may call the service interface, never import another module's ORM models or query its tables. Enforced by `import-linter` in CI.

| Module | Responsibility | Owns tables |
|---|---|---|
| **core** (shared kernel, not a module) | Config, DB session factory with tenant context, security primitives (hashing, JWT, encryption), error types, telemetry setup, pagination, idempotency helper, **`ObjectStorage` interface + S3 implementation**. | `idempotency_keys` |
| **identity** | Tenants, users, memberships, roles/permissions, login, refresh tokens, API keys, (later) OIDC SSO. Produces the `Principal` (user/api-key + tenant + permissions) used everywhere. | `tenants`, `users`, `memberships`, `roles`, `role_permissions`, `api_keys`, `refresh_tokens` |
| **knowledge** | Collections, document upload, parsing, chunking, embedding (via gateway), indexing, hybrid retrieval, reranking, document-level ACLs. | `collections`, `documents`, `document_chunks`, `ingestion_jobs` |
| **gateway** | The only path to LLMs/embedding models. Model catalog, routing policies, fallback chains, retries, circuit breakers, caching (exact + semantic), budgets & quotas, cost computation, usage ledger, provider credential management, Langfuse instrumentation. | `provider_credentials`, `model_deployments`, `routing_policies`, `llm_requests`, `budgets` |
| **guardrails** | Input checks (size, prompt-injection heuristics/classifier, PII detection), output checks (PII redaction, JSON-schema validation, groundedness/citation check), tool-call policy evaluation. Pure library called by gateway, knowledge and agents. | `guardrail_policies`, `guardrail_events` |
| **tools** | MCP server registry per tenant, tool discovery & schema caching, tool allowlists, risk classification, invocation with timeouts, tool-call audit. Built-in tools (RAG search, HTTP fetch with egress allowlist, calculator). | `mcp_servers`, `tools`, `tool_invocations` |
| **agents** | Agent definitions (graph template + config + allowed tools + model policy), run lifecycle, LangGraph execution, checkpoint persistence, HITL approvals, run event streaming, resume/cancel/retry. | `agents`, `agent_runs`, `agent_run_events`, `approvals`, + LangGraph checkpoint tables |
| **conversations** | Chat sessions and message history for RAG chat (thin; may merge into agents). | `conversations`, `messages` |
| **evals** | Datasets, test cases, eval runs against a target (RAG pipeline / agent / prompt version), scorers (deterministic + LLM-as-judge), regression comparison against baselines. | `eval_datasets`, `eval_cases`, `eval_runs`, `eval_results` |
| **audit** | Append-only security/audit trail (who did what, in which tenant). | `audit_log` |

### 2.3 Communication patterns

| Pattern | Used for | Mechanism |
|---|---|---|
| In-process function call | Module → module (e.g. agents → gateway, knowledge → gateway) | Python call through service interface; shares the request's DB session/transaction when appropriate. |
| Async task | Anything > ~2s or that must survive a request: ingestion, agent runs, eval runs | API writes a row (`ingestion_jobs`, `agent_runs`) **in the same transaction** as an outbox record, then publishes to RabbitMQ after commit. Task payload carries only IDs + tenant_id, never data. |
| Event streaming to clients | Chat tokens, agent run progress, approval requests | Worker → Redis pub/sub channel `run:{id}` → API SSE endpoint. Events are also persisted to `agent_run_events` so a reconnecting client can replay from `Last-Event-ID`. |
| Periodic jobs | Stale-run reaper, budget window rollover, MCP tool schema refresh, nightly evals | Celery beat. |
| External | LLM providers, MCP servers | HTTPS with timeouts, retries, circuit breakers; all through gateway/tools modules. |

**Task dispatch consistency (decided):** tasks are published in an **after-commit hook** (never inside the transaction, so a worker can never see an uncommitted row). If publishing fails or the process dies between commit and publish, the job row stays `QUEUED`/`PENDING`, and the beat **reaper** re-enqueues jobs stuck longer than N minutes. Combined with idempotent tasks, this gives at-least-once execution without a full outbox table. A transactional outbox can be added later if the reaper latency becomes a problem.

### 2.4 Key request flows

**A. RAG chat (streaming)**
1. `POST /v1/chat/completions` (SSE) → auth → tenant context → rate limit.
2. guardrails.check_input → knowledge.retrieve(query, collections, principal) → hybrid search with ACL filter → rerank → top-k chunks.
3. Prompt assembled with retrieved chunks clearly delimited as *untrusted data* + citation IDs.
4. gateway.complete(stream=True, policy="chat-default") → routing → cache lookup → provider → stream tokens.
5. guardrails.check_output (PII redaction, citation validation) on stream completion.
6. Usage row written to `llm_requests`; trace in OTel + Langfuse; message persisted.

**B. Document ingestion**
1. `POST /v1/collections/{id}/documents` (multipart, size-capped, streamed) → upload original to object storage at `tenants/{tenant_id}/documents/{document_id}/v{version}/original` → `documents` row `status=PENDING` with `storage_key` → enqueue `ingest.parse` after commit. (If the DB insert fails after upload, an orphan-object sweeper removes keys with no matching row.)
2. Worker: parse (type-sniffed, sandboxed, time/size-limited) → normalize → chunk (structure-aware, ~500–800 tokens, overlap) → compute content hash (skip unchanged chunks on re-ingest) → batch embed via gateway → upsert chunks with `tsvector` + `embedding` → `status=READY`.
3. Each stage idempotent and checkpointed in `ingestion_jobs.stage`; failure marks `FAILED` with error, retryable.

**C. Agent run with human approval**
1. `POST /v1/agents/{id}/runs` → `agent_runs` row `QUEUED` → enqueue `agents.execute(run_id)`.
2. Worker acquires a Redis lock on `run_id`, loads LangGraph graph, invokes with `thread_id=run_id` and Postgres checkpointer.
3. Node proposes a tool call → tools module evaluates policy: `risk=high` → LangGraph `interrupt()` → checkpoint saved → `approvals` row `PENDING` → run `AWAITING_APPROVAL` → worker releases (no worker held while waiting).
4. Approver calls `POST /v1/approvals/{id}/decision` (RBAC: `approvals:decide`) → run re-enqueued → worker resumes from checkpoint with `Command(resume=decision)`.
5. Run completes → `SUCCEEDED`, events streamed throughout.

---

## 3. Multi-Tenancy, Authentication & RBAC

### 3.1 Tenancy model
- **Shared database, shared schema, `tenant_id` column on every tenant-owned table.** Simplest model that scales to thousands of tenants. (Schema-per-tenant/db-per-tenant reserved for a future "dedicated" enterprise tier.)
- **Postgres Row-Level Security** on every tenant table:
  ```sql
  ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
  ALTER TABLE documents FORCE ROW LEVEL SECURITY;
  CREATE POLICY tenant_isolation ON documents
    USING (tenant_id = current_setting('app.tenant_id')::uuid)
    WITH CHECK (tenant_id = current_setting('app.tenant_id')::uuid);
  ```
- Each request/task opens a transaction and sets `app.tenant_id` transaction-locally (`set_config(..., true)` with bind parameters). If it is unset, helper functions return NULL, so queries return **zero rows** and writes fail `WITH CHECK` (fail closed). Pre-authentication lookups use separate, read-only capability settings. Details: §18.2–18.5 and ADR-0011.
- App connects as `nexus_app` role (no `BYPASSRLS`, not table owner). Migrations run as a separate `nexus_owner` role. A narrow `nexus_admin` path (platform operators) is explicit and audited.
- Application code *also* filters by tenant (defence in depth; also lets the planner use composite indexes `(tenant_id, …)`).
- Celery tasks always receive `tenant_id` and set the context before touching data; a decorator `@tenant_task` enforces this.
- Redis keys, cache keys, Langfuse metadata and file storage paths are all namespaced by `tenant_id`.

### 3.2 Authentication
- **Users:** email + password (Argon2id), short-lived access JWT (15 min, signed with rotating asymmetric keys, `kid` header) + opaque refresh token (hashed in DB, rotated on use, reuse detection revokes the family). Refresh token **only** in an `HttpOnly; Secure; SameSite=Strict` cookie, with refresh and logout protected by a signed double-submit CSRF token (§18.6, ADR-0012).
- **Machine clients:** API keys `nx_live_<prefix>_<secret>`; only a SHA-256 hash + prefix stored; scoped to tenant + role + optional expiry.
- **Stretch:** Google and Microsoft (Entra ID) enterprise SSO via OIDC, per tenant. The MVP schema avoids blocking it: `users.password_hash` is nullable, and a future `user_identities(user_id, provider, subject, tenant_id)` table + `identity_providers(tenant_id, provider, client_id, encrypted_secret, allowed_domains)` can be added without changing existing tables.
- A user may belong to multiple tenants; the active tenant is selected at token issuance (`tid` claim) — never taken from a client-supplied header alone.

### 3.3 RBAC
- System roles per tenant: `owner`, `admin`, `developer`, `member`, `viewer`, `approver`. **One role per membership** in M1; `approver` is a separate role (decision D2). Combinable and custom roles come later.
- Permissions are strings, e.g. `documents:write`, `agents:run`, `approvals:decide`, `billing:read`, `tools:manage`, `gateway:configure`.
- Enforced via FastAPI dependency: `Depends(require("agents:run"))`. Permissions are resolved from the database **on every request** (one indexed query), so revocation takes effect immediately. The Redis permission cache is deferred to M9 (decision D4, §18.1).
- **Document-level ACL** in knowledge: collections have visibility (`tenant`, `restricted`) + allowed role/group list; retrieval filters chunks by the caller's principal *inside the SQL query* (never post-filter in Python after the LLM sees it).

---

## 4. Database Schema (initial)

Conventions: UUIDv7 primary keys (time-ordered, index-friendly), `tenant_id uuid not null` on all tenant tables, `created_at/updated_at timestamptz`, soft delete only where business-required (`deleted_at`), JSONB for extensible `metadata`.

### 4.1 Identity
> Superseded in detail by §18.4: adds `auth_sessions` and `invitations`, `UNIQUE NULLS NOT DISTINCT` on roles, composite FKs, and the audit_log changes.

```
tenants(id, slug UNIQUE, name, plan, status, settings jsonb, created_at)
users(id, email UNIQUE citext, password_hash NULL (SSO-ready), full_name, is_platform_admin, status, created_at, last_login_at)
memberships(id, tenant_id→tenants, user_id→users, role_id→roles, status, UNIQUE(tenant_id,user_id))
roles(id, tenant_id NULL=system, name, description, UNIQUE(tenant_id,name))
role_permissions(role_id→roles, permission text, PK(role_id,permission))
api_keys(id, tenant_id, name, prefix UNIQUE, key_hash, role_id, created_by, expires_at, last_used_at, revoked_at)
refresh_tokens(id, user_id, tenant_id, family_id, token_hash UNIQUE, expires_at, revoked_at, replaced_by)
```

### 4.2 Knowledge
```
embedding_spaces(id, provider, model, dimensions, distance(cosine), status(ACTIVE|BUILDING|RETIRED),
                 chunk_table, created_at)            -- platform-level registry, no tenant_id
  -- seed row: ('openai', 'text-embedding-3-small', 1536, cosine, ACTIVE, 'document_chunks')
collections(id, tenant_id, name, description, visibility, allowed_role_ids uuid[],
            embedding_space_id→embedding_spaces, chunking_config jsonb, created_by, UNIQUE(tenant_id,name))
documents(id, tenant_id, collection_id, title, source_type(upload|url|connector), source_uri,
          storage_key (object storage key, never bytes), mime_type, size_bytes, content_hash,
          status(PENDING|PROCESSING|READY|FAILED), error, metadata jsonb, version int, created_by, created_at)
document_chunks(id, tenant_id, collection_id, document_id, chunk_index, content text,
                content_hash, token_count, metadata jsonb (page, heading path…),
                embedding_space_id→embedding_spaces, embedded_at,
                embedding vector(1536),
                tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED)
  INDEX hnsw (embedding vector_cosine_ops)  WITH (m=16, ef_construction=64)
  INDEX gin  (tsv)
  INDEX btree (tenant_id, collection_id)
ingestion_jobs(id, tenant_id, document_id, stage, attempts, status, error, started_at, finished_at)
```
Notes:
- **Embedding model metadata & future migrations.** Every chunk records which `embedding_space` produced its vector; queries embed with the collection's space and only search chunks of that space (never mix vector spaces). To migrate (e.g., to `text-embedding-3-large` 3072-d or a reduced dimension): (1) insert new `embedding_spaces` row `BUILDING` with its own chunk table/column; (2) background Celery job re-embeds chunks in batches (resumable, rate-limited, costed in the ledger); (3) run eval set against both spaces; (4) flip collection → new space atomically; (5) retire old index after a grace period. Text, `tsv` and metadata are reused, only vectors are recomputed.
- `text-embedding-3-small` at 1536-d: ~6 KB per vector (float32) → ~6 GB vectors + HNSW overhead per 1M chunks. `halfvec(1536)` halves this with negligible recall loss; evaluate in M9.
- With many tenants, HNSW + `WHERE tenant_id=…` can under-return; mitigate with pgvector 0.8 `hnsw.iterative_scan`, and partition `document_chunks` by `tenant_id` hash only if benchmarks show need.

### 4.3 Gateway & usage
```
provider_credentials(id, tenant_id NULL=platform, provider, name, encrypted_secret bytea,
                     key_version, created_by, rotated_at)
model_deployments(id, tenant_id NULL=platform, alias ("chat-default"), provider, model_name,
                  credential_id, capabilities jsonb(tools,vision,json), context_window,
                  input_cost_per_mtok, output_cost_per_mtok, enabled)
routing_policies(id, tenant_id NULL=platform, name, strategy(priority|cost|latency|weighted),
                 chain jsonb [ordered deployment ids + conditions], max_retries, timeout_ms)
llm_requests(id, tenant_id, request_id, trace_id, principal_type, principal_id,
             feature(chat|rag|agent|eval|embedding), agent_run_id NULL, policy, deployment_id,
             provider, model, attempt, fallback_from NULL, status, error_type,
             prompt_tokens, completion_tokens, cached bool, cost_usd numeric(12,6),
             latency_ms, ttft_ms, created_at)
  -- append-only ledger; monthly range partitioning when volume warrants
budgets(id, tenant_id, scope(tenant|user|api_key|agent), scope_id, period(day|month),
        limit_usd, soft_limit_pct, action_on_exceed(block|alert|downgrade))
```
Real-time budget counters live in Redis (`INCRBYFLOAT`), reconciled from `llm_requests` periodically (Postgres is truth).

### 4.4 Agents, tools, approvals
```
agents(id, tenant_id, name, description, graph_type(rag_qa|react_tools|plan_execute|custom),
       config jsonb, system_prompt, routing_policy_id, allowed_tool_ids uuid[],
       max_steps, max_cost_usd, version, status, created_by)
agent_runs(id, tenant_id, agent_id, agent_version, thread_id, status(QUEUED|RUNNING|
           AWAITING_APPROVAL|SUCCEEDED|FAILED|CANCELLED|TIMED_OUT), input jsonb, output jsonb,
           error, step_count, cost_usd, worker_id, heartbeat_at, attempt, started_at, finished_at,
           idempotency_key, created_by)
agent_run_events(id bigserial, tenant_id, run_id, seq, type, payload jsonb, created_at)
approvals(id, tenant_id, run_id, tool_invocation_id, requested_action jsonb, risk_level,
          status(PENDING|APPROVED|REJECTED|EXPIRED), decided_by, decision_note, expires_at, decided_at)
mcp_servers(id, tenant_id, name, transport(streamable_http|stdio[admin]), url,
            auth_config_encrypted, status, last_synced_at)
tools(id, tenant_id, mcp_server_id NULL=builtin, name, description, input_schema jsonb,
      risk_level(low|medium|high), requires_approval bool, enabled)
tool_invocations(id, tenant_id, run_id, tool_id, arguments jsonb (redacted), result_summary,
                 status, idempotency_key, latency_ms, error, created_at)
-- LangGraph PostgresSaver tables: checkpoints, checkpoint_blobs, checkpoint_writes (library-managed,
-- keyed by thread_id = agent_runs.id; access goes through agents module only)
```

### 4.5 Guardrails, evals, audit, misc
```
guardrail_policies(id, tenant_id, name, config jsonb (pii: redact|block, injection: threshold, …))
guardrail_events(id, tenant_id, request_id, stage(input|output|tool), rule, action, details jsonb)
eval_datasets(id, tenant_id, name, target_type(rag|agent|prompt), description, version)
eval_cases(id, tenant_id, dataset_id, input jsonb, expected jsonb (answer, relevant_doc_ids,
           expected_tool_calls), tags text[])
eval_runs(id, tenant_id, dataset_id, target_config jsonb (agent version, model, prompt hash,
          retrieval params), status, summary_metrics jsonb, baseline_run_id, git_sha, created_at)
eval_results(id, tenant_id, eval_run_id, case_id, output jsonb, scores jsonb, latency_ms, cost_usd, passed)
audit_log(id bigserial, tenant_id, actor_type, actor_id, action, resource_type, resource_id,
          ip, user_agent, details jsonb, created_at)   -- append-only (no UPDATE/DELETE grants)
conversations(id, tenant_id, user_id, title, collection_ids uuid[], created_at)
messages(id, tenant_id, conversation_id, role, content, citations jsonb, llm_request_id, created_at)
idempotency_keys(tenant_id, key, request_hash, response jsonb, status, expires_at, PK(tenant_id,key))
```

---

## 5. API Boundaries

Versioned under `/v1`. JSON, cursor pagination, RFC 9457 problem-details errors, `Idempotency-Key` header on all non-idempotent POSTs that create work or spend money, `X-Request-ID` echoed. OpenAPI spec is the contract; frontend client generated from it.

| Area | Endpoints (representative) | Permission |
|---|---|---|
| Auth | `POST /v1/auth/login`, `/refresh`, `/logout`, `/switch-tenant`; `GET /v1/me` | public / authenticated |
| Tenants & members | `GET/PATCH /v1/tenant`, `GET/POST/DELETE /v1/members`, `/v1/roles` | `tenant:admin` |
| API keys | `GET/POST/DELETE /v1/api-keys` | `apikeys:manage` |
| Collections & docs | `CRUD /v1/collections`, `POST /v1/collections/{id}/documents`, `GET /v1/documents/{id}` (status), `DELETE`, `POST /v1/documents/{id}/reindex` | `documents:read/write` |
| Retrieval | `POST /v1/search` (hybrid; returns chunks + scores, debug mode exposes per-retriever ranks) | `documents:read` |
| Chat | `POST /v1/chat/completions` (SSE), `CRUD /v1/conversations` | `chat:use` |
| LLM gateway | `POST /v1/llm/chat/completions` (OpenAI-compatible shape, tenant-authenticated), `POST /v1/llm/embeddings`, `GET /v1/models` | `gateway:use` |
| Gateway config | `CRUD /v1/gateway/credentials`, `/deployments`, `/routing-policies`, `/budgets` | `gateway:configure` |
| Agents | `CRUD /v1/agents`, `POST /v1/agents/{id}/runs`, `GET /v1/runs/{id}`, `GET /v1/runs/{id}/events` (SSE w/ replay), `POST /v1/runs/{id}/cancel`, `/retry` | `agents:read/run/manage` |
| Approvals | `GET /v1/approvals?status=pending`, `POST /v1/approvals/{id}/decision` | `approvals:decide` |
| Tools / MCP | `CRUD /v1/mcp-servers`, `POST /v1/mcp-servers/{id}/sync`, `GET/PATCH /v1/tools` | `tools:manage` |
| Guardrails | `CRUD /v1/guardrail-policies`, `GET /v1/guardrail-events` | `tenant:admin` |
| Evals | `CRUD /v1/eval-datasets`, `/cases`, `POST /v1/eval-runs`, `GET /v1/eval-runs/{id}`, `GET /v1/eval-runs/{id}/compare/{baseline}` | `evals:*` |
| Usage | `GET /v1/usage?group_by=model,day,user` , `GET /v1/usage/export` | `billing:read` |
| Observability summary | `GET /v1/observability/summary?window=24h` (request/error counts, p50/p95 latency, fallback rate, cache hit rate, run status counts, pending approvals — aggregated from `llm_requests`/`agent_runs`, tenant-scoped) + configured deep-link URLs to Grafana/Langfuse | `observability:read` |
| Audit | `GET /v1/audit-log` | `audit:read` |
| Ops | `GET /healthz` (liveness), `GET /readyz` (DB/Redis/broker), `GET /metrics` (Prometheus, internal network only) | none / internal |
| Platform admin | `/v1/admin/tenants…` (separate router, platform-admin only, fully audited) | platform admin |

Internal module boundary rule: **routers are thin** (validate → call service → serialize). Business logic lives in services; services receive an explicit `TenantContext/Principal`.

---

## 6. Core Subsystem Designs

### 6.1 Enterprise RAG with hybrid retrieval
- **Parsing:** `pypdf`/`pdfplumber`, `python-docx`, HTML → text with structure (headings, tables). (Unstructured/Docling optional later.) Parsing runs only in workers, with timeouts and size limits.
- **Chunking:** structure-aware recursive splitting (respect headings/paragraphs), token-based size, overlap, heading path stored in metadata (used in prompt + citations).
- **Retrieval pipeline:**
  1. Optional query rewriting (LLM, cheap model) for conversational follow-ups.
  2. **Dense:** pgvector cosine top-N (N≈50) with tenant + collection + ACL filter.
  3. **Lexical:** Postgres `websearch_to_tsquery` + `ts_rank_cd` top-N. (Upgrade path: `pg_search`/ParadeDB BM25 if ranking quality requires.)
  4. **Fusion:** Reciprocal Rank Fusion (k=60) — robust, no score calibration needed. Done in one SQL statement with CTEs.
  5. **Rerank (pluggable, off by default in MVP):** `Reranker` interface with implementations `none` (RRF order, default), `llm` (cheap model scores top-20 via gateway — uses existing providers), and `local_cross_encoder` (`bge-reranker-base` via ONNX/fastembed, no PyTorch, runs only on a dedicated `rerank` worker queue to keep the main image small). Enabled per collection after evals show a gain worth the latency/cost.
  6. Context packing with token budget, dedupe adjacent chunks, citations `[n]` mapped to chunk IDs.
- **Quality loop:** every retrieval logs query, chunk IDs, ranks → feeds eval datasets and debug UI.

### 6.2 LLM gateway
Pipeline for every call: `authorize → budget pre-check → input guardrails → cache lookup → route → (retry/fallback loop with circuit breaker) → output guardrails → cost calc → ledger write → trace`.
- **Provider abstraction:** a `ProviderAdapter` protocol (`complete`, `stream`, `embed`, `capabilities`, `normalize_error`) with one implementation backed by LiteLLM. Adding a provider = adapter config + `model_deployments` rows + price entries; no changes in calling modules. Callers only ever reference **aliases** (`chat-default`, `chat-fast`, `embed-default`), never provider model names.
- **Default policies (seeded):**
  - `chat-default`: OpenAI `gpt-4.1`-class → fallback Anthropic `claude-sonnet`-class.
  - `chat-fast` (query rewriting, LLM rerank, judges in CI smoke): OpenAI mini-class → Anthropic haiku-class.
  - `embed-default`: OpenAI `text-embedding-3-small` only (no cross-provider fallback: vectors from different models are incompatible).
  - `dev-local` (only when `ENABLE_OLLAMA=true`): Ollama chat model; never seeded in staging/prod.
  - Exact model IDs are configuration, pinned per environment, and changes go through the eval gate.
- **Cross-provider fallback caveats:** LiteLLM normalizes tool-calling/streaming formats, but behaviour differs (system-prompt handling, JSON/structured-output support, tool-call strictness, context windows). Each agent template declares required capabilities; the router only falls back to deployments that satisfy them, and evals run against **both** primary and secondary to catch drift.
- **Routing strategies:** priority chain (default), cheapest-capable (match required capabilities: tools/vision/JSON/context length), latency-based (EWMA of recent TTFT in Redis), weighted (A/B).
- **Fallback:** on retryable errors (429, 5xx, timeout, connection) retry same deployment with jittered backoff (max 2), then next in chain. Non-retryable (400 invalid request, content-policy) fail immediately. Context-length errors may route to a larger-context model.
- **Circuit breaker** per deployment in Redis: open after X failures in window, half-open probe after cooldown → stops hammering a dead provider and cuts tail latency.
- **Streaming fallback:** fallback only allowed before first token is sent to client; after that, failure surfaces as a stream error event.
- **Caching:** (1) exact cache — key = hash(tenant, model, messages, params), only for `temperature=0` or explicit opt-in; (2) embedding cache by content hash; (3) semantic cache — opt-in per policy, tenant-scoped, high similarity threshold, never for tool-calling/agent steps.
- **Cost tracking:** tokens from provider usage → price table (`model_deployments` override LiteLLM map) → `cost_usd` → ledger + Redis counters. Budget actions: block (HTTP 402/429 with problem detail), alert, or downgrade to a cheaper policy.
- **Credentials:** envelope encryption (data key per record, master key from env/KMS), never returned by API, never logged.

### 6.3 Agent orchestration (LangGraph)
- Start with **3 prebuilt graph templates**, parameterized by config (no arbitrary user code):
  1. `rag_qa` — retrieve → grade relevance → (rewrite & retry | answer) → groundedness check.
  2. `react_tools` — tool-calling loop with step/cost limits and approval interrupts.
  3. `plan_execute` — planner → executor (tools) → reflect → finalize.
- **Limits** enforced in graph state: `max_steps`, `max_cost_usd`, wall-clock timeout, max tool calls per tool.
- **State** is a typed Pydantic/TypedDict; large artifacts stored by reference, not in checkpoints.
- **Run lifecycle** mirrored into `agent_runs` (LangGraph checkpoint = execution state; `agent_runs` = business state & query surface).

### 6.4 MCP tool integration
- Use official `mcp` Python SDK as client. Tool schemas fetched on sync and cached in `tools`; tenants enable tools and set `risk_level` / `requires_approval`.
- Per-invocation: JSON-schema validation of arguments, timeout, output size cap, output marked as untrusted, invocation logged with redacted args.
- Connection pooling/sessions per (tenant, server) with idle eviction.

### 6.5 Guardrails & HITL
- **Input:** max size, prompt-injection detection (heuristics + optional small classifier model), PII detection with policy `allow|redact|block`, topic/deny lists. PII detection starts with Presidio's **pattern recognizers + small spaCy model (`en_core_web_sm`)** to keep image/RAM small; the large NER model is optional.
- **Output:** PII redaction, JSON-schema validation with one repair attempt, citation validity (cited chunk IDs must exist in retrieved set), optional LLM-judge groundedness for high-stakes agents.
- **Tool policy:** `low` auto-run; `medium` auto-run + audit; `high` (writes, sends, payments, deletes) → `interrupt()` and approval. Approvals expire (default 24h) → run `TIMED_OUT` or resumes with rejection.
- Every guardrail decision written to `guardrail_events` (observable, tunable).

### 6.6 Admin console (minimal Next.js)
Scope deliberately small; functional over polished. Uses a component library (shadcn/ui + Tailwind) and a generated TypeScript client from OpenAPI. Screens:
1. **Organization** — tenant settings, members & roles, invitations, API keys.
2. **Documents** — collections, upload, ingestion status, re-index, search playground (shows dense/lexical/fused ranks for debugging).
3. **Agents** — agent definitions (template + config), start run, run timeline (streamed events, tool calls, cost), cancel/retry. Includes a simple chat view for RAG.
4. **Approvals** — pending inbox, request details (tool, arguments, risk), approve/reject with note.
5. **Usage** — cost and tokens by model/day/user/agent, budgets and current burn.
6. **Observability** — summary tiles from `/v1/observability/summary`, recent failures, provider health/circuit state, deep links to Grafana dashboards and Langfuse traces (filtered by tenant/trace id).

Auth: access token in memory, refresh token in HttpOnly cookie via a Next.js route handler (BFF pattern) so tokens are never in `localStorage`.

### 6.7 Object storage abstraction
- `ObjectStorage` protocol in `core/storage`: `put(key, stream, content_type, metadata)`, `get(key) -> stream`, `delete(key)`, `head(key)`, `presigned_get(key, ttl)`, `presigned_put(key, ttl, max_size)`.
- One implementation, `S3ObjectStorage` (aioboto3), configured by `S3_ENDPOINT_URL` (SeaweedFS in dev; unset for AWS), `S3_BUCKET`, `S3_REGION`, credentials via env (dev) or IAM role (AWS/K8s IRSA). An in-memory fake exists only in the test suite (never in application code).
- Key layout: `tenants/{tenant_id}/documents/{document_id}/v{version}/original`, `…/derived/{name}` (e.g., extracted text). Tenant prefix is **derived server-side** from the authenticated context, never from client input.
- Single bucket per environment, private, server-side encryption on, versioning optional; downloads via short-lived presigned URLs after an RBAC check.
- Deletion: document delete → DB soft-delete + async object deletion task; nightly orphan sweeper reconciles objects vs. rows.

---

## 7. Security Risks & Mitigations

| # | Risk | Mitigation |
|---|---|---|
| 1 | **Cross-tenant data leakage** (the #1 risk in multi-tenant AI) | RLS with `FORCE`, app role without BYPASSRLS, tenant from token not header, tenant-namespaced cache keys/Redis/storage/Langfuse, dedicated **tenant isolation test suite** that attempts cross-tenant access on every endpoint. |
| 2 | **Indirect prompt injection** via documents, web pages, tool outputs | Retrieved/tool content delimited and labelled as untrusted data; agents can't escalate privilege (tools run with the *caller's* permissions); high-risk tools always require human approval; tool allowlists per agent; injection classifier on tool outputs; output guardrails. |
| 3 | **Excessive agency / unintended side effects** | Least-privilege tool allowlists, step/cost limits, HITL on high-risk actions, idempotency keys on side-effecting tools, dry-run mode. |
| 4 | **SSRF** via MCP server URLs, URL ingestion, HTTP tool | Egress allowlist, resolve-then-connect with private/link-local/metadata IP blocking (169.254.169.254 etc.), no redirects to private ranges, timeouts. |
| 5 | **Arbitrary code execution** via stdio MCP servers or file parsers | Tenants can only register remote MCP servers; stdio admin-only in sandboxed container; parsers run in workers with resource limits; no `pickle` of untrusted data; zip-bomb/size checks. |
| 6 | **Secret exposure** (provider keys, MCP auth) | Envelope encryption at rest, write-only API fields, secret redaction in logs/traces/Langfuse, key rotation support, `.env` never committed, secret scanning in CI. |
| 7 | **Denial of wallet / cost abuse** | Per-tenant/user/key budgets, rate limits (requests + tokens), max tokens per request, agent cost caps, anomaly alerts in Grafana. |
| 8 | **Auth weaknesses** | Argon2id, short-lived JWT with key rotation, refresh token rotation + reuse detection, login rate limiting/lockout, API keys hashed, CSRF protection for cookie flows, strict CORS. |
| 9 | **PII leakage into logs / third-party observability (Langfuse Cloud)** | Prompt/completion content leaves our infrastructure when sent to Langfuse Cloud. Redaction runs before export; per-tenant `llm_trace_content: full | redacted | metadata_only` (default `redacted`); choose Langfuse region (EU/US) per data-residency needs; Langfuse keys env-only and never exposed to the frontend. |
| 9b | **Object storage exposure** | Private bucket, no public ACLs, tenant prefix derived server-side, presigned URLs short-lived and issued only after RBAC check, upload size/type validated server-side, dev object-store credentials are generated per checkout and never used outside local dev. |
| 10 | **Cache poisoning / cross-user semantic cache hits** | Cache keys include tenant + ACL scope hash; semantic cache opt-in and disabled for personalized/agent flows. |
| 11 | **Broken object-level authorization (BOLA/IDOR)** | Every lookup scoped by tenant (RLS) **and** checked against principal permissions/ACL; UUIDs not sequential IDs; tests per endpoint. |
| 12 | **Supply-chain** | Locked dependencies (`uv.lock`), `pip-audit`/`npm audit`, Trivy image scan, pinned base images by digest, Dependabot. |
| 13 | **Audit/compliance gaps** | Append-only `audit_log` for auth, config, approvals, data access by admins; no UPDATE/DELETE grants on it. |

---

## 8. Failure Handling & Recovery

| Failure | Detection | Handling / recovery |
|---|---|---|
| LLM provider 429/5xx/timeout | Exception classes from LiteLLM, latency timeout | Jittered retry → fallback chain → circuit breaker opens → degrade with clear error. Metrics + alert on fallback rate. |
| Provider outage mid-stream | Stream error after first token | No silent fallback (would duplicate content); emit SSE `error` event, persist partial message flagged incomplete; client can retry. |
| Worker crash during agent run | `heartbeat_at` stale (worker updates every ~15s) | Celery `acks_late` + RabbitMQ redelivers; plus beat **reaper** re-enqueues `RUNNING` runs with stale heartbeat. Worker resumes from **last LangGraph checkpoint**. Redis lock per run prevents double execution. `attempt` counter; after N attempts → `FAILED` + DLQ. |
| Duplicate task delivery | Same `run_id`/`job_id` | All tasks idempotent: check status before work, lock per entity, upserts keyed by content hash, tool calls carry idempotency keys. |
| Side-effecting tool executed but checkpoint not saved | Replay would re-run the tool | Tool invocation recorded with idempotency key *before* execution; on resume, existing successful invocation result is reused instead of re-calling. |
| Ingestion failure (bad file, parser crash) | Exception / timeout | Per-stage status, bounded retries for transient errors, `FAILED` with readable error for permanent ones; re-ingest only reprocesses changed chunks. |
| Embedding provider (OpenAI) down | Gateway errors / circuit open on `embed-default` | No cross-provider fallback (incompatible vectors; Anthropic has no embeddings). **Ingestion:** task retries with exponential backoff (up to hours); document stays `PROCESSING`. **Query time:** retrieval degrades to **lexical-only** search, response flagged `degraded: true`, metric incremented. Query embeddings cached by hash reduce exposure. |
| OpenAI chat down | Circuit open on primary | `chat-*` policies fall back to Anthropic (capability-matched); alert on sustained fallback. |
| Langfuse Cloud unreachable | Export errors | Exporter is async, bounded queue, drops on overflow with a counter metric; never blocks or fails a user request. |
| Object storage (SeaweedFS/S3) unavailable | Storage client errors | Uploads return 503; ingestion tasks retry with backoff; search/chat unaffected (they don't read originals). |
| Redis unavailable | Connection errors | Cache: fail open (bypass). Rate limit: fall back to coarse in-process limiter. Budget counters: fall back to DB check (slower). SSE: clients fall back to polling `/runs/{id}/events`. |
| RabbitMQ unavailable | Publish failure | Job rows stay `PENDING`; reaper/outbox re-publishes on recovery; `/readyz` reports degraded. |
| Postgres unavailable | Connection errors | API returns 503 (fail closed — no data source of truth); readiness probe fails; pool with pre-ping and bounded timeouts. |
| Approval never answered | `expires_at` passed | Beat job expires approval → run resumes with "rejected/expired" path or `TIMED_OUT`. |
| Runaway agent | Step/cost/time counters | Hard stop → `FAILED` with reason; partial output preserved. |
| Client disconnects from SSE | Request cancelled | Chat: cancel generation to save cost. Agent runs: continue in background; client reconnects with `Last-Event-ID`. |
| Bad deploy / regression | CI eval gate, error-rate alerts | Eval regression gate blocks merge; image tags are immutable → rollback = redeploy previous tag; migrations follow expand/contract so rollback is safe. |

Graceful shutdown: API drains in-flight requests; workers use warm shutdown (finish current task or checkpoint and re-queue).

---

## 9. Observability

- **Tracing (OTel):** auto-instrument FastAPI, SQLAlchemy, Redis, httpx, Celery; manual spans for retrieval stages, gateway attempts, LangGraph nodes, tool calls. Trace context propagated into Celery task headers so a run is one trace. Attributes follow OTel GenAI semantic conventions (`gen_ai.request.model`, `gen_ai.usage.input_tokens`…). Every span tagged `tenant.id`.
- **Langfuse:** one trace per chat/agent run; generations with prompt, completion, tokens, cost; eval scores pushed back; prompt versions linked.
- **Metrics (Prometheus):** HTTP RED metrics; `llm_requests_total{provider,model,status}`, `llm_latency_seconds`, `llm_ttft_seconds`, `llm_cost_usd_total{tenant}`, `llm_fallbacks_total`, `circuit_breaker_state`; `retrieval_latency_seconds{stage}`; `cache_hits_total{type}`; Celery queue depth/task duration/failures; `agent_runs{status}`; `approvals_pending`.
- **Logs:** structured JSON (structlog) with `request_id`, `trace_id`, `tenant_id`; content redacted.
- **Grafana dashboards (as code):** Platform overview, LLM gateway (cost/latency/errors by provider), RAG quality & latency, Workers & queues, Tenant cost. Alerts: error rate, fallback rate spike, queue backlog, budget burn rate, stale runs.

---

## 10. Testing & Benchmarking Strategy

| Layer | What | Tools | Where it runs |
|---|---|---|---|
| Unit | Chunking, RRF fusion, routing decisions, cost calc, guardrail rules, RBAC resolution, graph node logic | pytest, hypothesis (property tests for chunker/fusion) | every commit |
| Integration | Repos & RLS against real Postgres+pgvector, Redis, RabbitMQ; Celery tasks end-to-end | Testcontainers | every PR |
| **Tenant isolation suite** | For each endpoint/resource: tenant B tries to read/update/delete tenant A's objects via API and directly via DB session with B's context — must fail | pytest parametrized over route table | every PR (blocking) |
| Gateway | Fallback, retries, circuit breaker, budget enforcement using a **fake provider** that can inject 429/500/timeouts/latency; plus a deterministic **fake 1536-d embedder** (hash-seeded) so retrieval tests run offline and free | pytest + respx / LiteLLM mock | every PR |
| Provider contract (live) | Small live smoke against OpenAI + Anthropic (and Ollama locally) to verify adapters, tool-calling and streaming normalization | pytest marker `live`, run on label/nightly with low token caps | nightly |
| Agents | Deterministic scripted fake LLM → assert graph path, interrupts, resume after simulated crash (kill mid-node, resume from checkpoint), cost limits | pytest | every PR |
| Contract | OpenAPI schema validity; fuzzing of endpoints | Schemathesis | every PR |
| Frontend | Components + critical flows (login, upload, chat, approve) | Vitest, Playwright | every PR (e2e on main) |
| **AI eval / regression** | Retrieval: Recall@k, MRR, nDCG on labelled query→doc sets. Generation: faithfulness/groundedness, answer relevance, citation accuracy (LLM-as-judge with fixed judge model + rubric), exact/semantic match where applicable. Agents: task success, correct tool selection, steps, cost. | Own eval runner (evals module) + optional Ragas/DeepEval scorers; results to Langfuse | PR: small "smoke" golden set (~30 cases) with thresholds vs. stored baseline; Nightly: full set. Regression > tolerance blocks merge. |
| Load / performance | Throughput & latency under concurrency | k6 or Locust; fake LLM provider with realistic latency to isolate *our* overhead | on demand + pre-release |
| Chaos / resilience | Kill workers mid-run, stop Redis/RabbitMQ, provider outage | scripted docker compose scenarios | pre-release |
| Security | SAST (Bandit/Ruff security rules), dependency audit, image scan, secret scan, prompt-injection red-team set | Bandit, pip-audit, Trivy, gitleaks, garak-style test set | CI + periodic |

**Benchmark targets (initial, to be validated):**
- Gateway overhead (excluding provider time): p95 < 30 ms.
- Hybrid search (incl. rerank excluded) over 1M chunks: p95 < 150 ms; with rerank < 500 ms.
- Ingestion: ≥ 50 pages/s per worker (excluding embedding provider limits).
- Agent resume after worker kill: < 30 s, zero duplicate side-effecting tool calls.
- Exact cache hit latency: p95 < 10 ms.
- Retrieval Recall@10 baseline established on golden set; hybrid must beat dense-only and lexical-only (this comparison is a showcase result).

---

## 11. Repository Layout (proposed)

```
nexus-ai/
├── backend/
│   ├── pyproject.toml / uv.lock
│   ├── src/nexus/
│   │   ├── main.py                 # FastAPI app factory
│   │   ├── worker.py               # Celery app
│   │   ├── core/                   # config, db, tenancy, security, telemetry, errors
│   │   ├── api/v1/                 # router composition only
│   │   └── modules/
│   │       ├── identity/  knowledge/  gateway/  guardrails/
│   │       ├── tools/     agents/     conversations/  evals/  audit/
│   │       └── <module>/{router.py, service.py, models.py, schemas.py, repository.py, tasks.py}
│   ├── migrations/                 # Alembic
│   └── tests/{unit,integration,isolation,agents,gateway}
├── frontend/                       # Next.js (TypeScript), generated API client
├── evals/datasets/                 # versioned golden sets (JSONL)
├── deploy/
│   ├── docker/                     # Dockerfiles (multi-stage, non-root)
│   ├── compose/                    # docker-compose.yml (+ observability profile)
│   ├── otel/  prometheus/  grafana/dashboards/
├── docs/                           # architecture, ADRs, runbooks
├── .github/workflows/              # ci.yml, evals.yml, release.yml
└── Makefile
```

Architecture Decision Records (ADRs) in `docs/adr/` for: modular monolith, RLS tenancy, pgvector over dedicated vector DB, LiteLLM as library, LangGraph checkpointing, RabbitMQ broker.

---

## 12. CI/CD & Deployment

- **CI (PR):** ruff + mypy + import-linter → unit → integration (service containers) → isolation suite → smoke evals (with recorded/cached LLM responses where possible to control cost; live-model smoke behind a label) → frontend lint/test → build images → Trivy scan.
- **CD (main):** build & push immutable images (`ghcr.io/...:<sha>`), run migrations as a one-off job (expand/contract pattern), deploy via compose on a VM (initial target); nightly full evals.
- **Environments:** `local` (compose), `ci`, `staging`, `prod` — same images, config via env vars (12-factor), secrets via environment/secret manager.

### 12.1 Kubernetes-compatibility rules (followed from M0, K8s itself out of scope)
- Processes are **stateless**; all state in Postgres, Redis, RabbitMQ, object storage. No reliance on local disk (uploads stream straight to object storage; temp files only in ephemeral scratch).
- All config via environment variables (pydantic-settings); secrets injectable as env or mounted files.
- **Probes:** `/healthz` (liveness: process alive, no dependency checks), `/readyz` (readiness: DB, Redis, broker). Workers expose a lightweight health check (Celery inspect ping / heartbeat file).
- **Graceful shutdown** on SIGTERM within a configurable grace period (API drains; workers warm-shutdown/re-queue).
- **Migrations as a one-off job** (`nexus migrate`), never run on app start (avoids races with multiple replicas).
- Logs to stdout as JSON; metrics on `/metrics`; OTLP endpoint configurable.
- One image, entrypoint selects role (`api | worker | beat | migrate`); runs as non-root, read-only root filesystem compatible.
- Singleton `beat` documented; no in-process schedulers in `api`.

### 12.2 Compose profiles & resource budget
Only what the current task needs is started. Approximate steady-state memory (dev, idle-to-light load):

| Profile | Services | Approx. RAM | When |
|---|---|---|---|
| `infra` (default) | postgres+pgvector (~400 MB), redis (~50 MB), rabbitmq (~200 MB), seaweedfs (~150 MB) | **~0.8 GB** | Always (backend dev usually runs api/worker on host or in containers). |
| `app` | api (~250 MB), worker ×1, concurrency 4 (~600 MB), beat (~120 MB) | ~1.0 GB | Full-container run / demos / CI e2e. |
| `web` | Next.js dev server (~600 MB–1 GB) | ~0.8 GB | Frontend work (M8+). |
| `observability` | otel-collector (~80 MB), prometheus (~250 MB), tempo (~250 MB), grafana (~150 MB) | ~0.75 GB | When working on/inspecting telemetry (M4+). Without it, OTel export is disabled or goes to console. |
| `ollama` | ollama + a small model (3–8B: ~3–8 GB RAM, optionally GPU) | **3–8 GB+** | Offline/local LLM testing only. Never started by default. |
| `rerank` (optional, later) | worker with ONNX cross-encoder (~700 MB) | ~0.7 GB | Only if reranking evaluated and enabled. |

- Typical dev session (`infra` + `app`): **~2 GB**. Everything except Ollama: **~3.5 GB**. Your machine (Docker: ~47 GB RAM, 24 CPUs) has ample headroom; the profiles matter mainly for laptops and CI runners (7 GB on GitHub-hosted runners → CI never starts `observability` or `ollama`).
- Services set `mem_limit`s and healthchecks; app containers `depends_on: condition: service_healthy`.
- Not started at all: Langfuse (Cloud), Loki, Jaeger, Kafka, Elasticsearch.

---

## 13. Milestone Roadmap

Each milestone ends with a working, demoable, tested increment.

| # | Milestone | Scope | Exit criteria |
|---|---|---|---|
| **M0** | Foundations | git init, monorepo layout, `uv` project, FastAPI skeleton (app factory, role-based entrypoint), pydantic-settings config + `.env.example`, structured JSON logging, Docker Compose with profiles (`infra`: Postgres+pgvector, Redis, RabbitMQ, SeaweedFS + bucket init; `app`), Alembic baseline + DB roles (`nexus_owner`, `nexus_app`), Celery skeleton with queues + a ping task, `ObjectStorage` interface + S3 impl with SeaweedFS integration test, `/healthz` `/readyz`, graceful shutdown, pre-commit (ruff, mypy), import-linter contract, GitHub Actions CI (lint, type, unit + integration via Testcontainers), ADRs. | `make up` boots `infra`+`app`; CI green; `/readyz` checks DB, Redis, broker; ping task round-trips; object put/get works against SeaweedFS. |
| **M1** | Identity, tenancy, RBAC, RLS, audit (design: §18) | Tenants, users, memberships, system roles and permissions, signup (flagged)/login/refresh/logout/switch-tenant, invitations, API keys (restricted), sessions with refresh rotation and reuse detection, signed double-submit CSRF, fail-closed rate limiting, RLS with FORCE on all tables, `scoped_session` / pre-auth sessions plus runtime guard, `tenant_task`, append-only audit log with transactional guarantees, CLI bootstrap and key tooling. | Isolation suite passes (API + direct `nexus_app` + catalog check); RBAC matrix enforced on all routes; refresh reuse revokes the session; revocation is immediate; audit atomicity proven; M0 suite still green. |
| **M2** | LLM gateway v1 | `ProviderAdapter` abstraction, OpenAI + Anthropic adapters (Ollama behind `ENABLE_OLLAMA`), provider credentials (encrypted), model deployments, seeded policies (`chat-default`, `chat-fast`, `embed-default`), retries + capability-aware fallback + circuit breaker, usage ledger + cost, budgets, exact cache, OpenAI-compatible endpoint, fake provider + fake embedder for tests. | Fault-injection tests prove OpenAI→Anthropic fallback/circuit breaker; cost per request recorded; budget block works; live smoke passes for both providers. |
| **M3** | Knowledge & hybrid RAG | `embedding_spaces` registry, collections, upload to object storage, async ingestion pipeline, parsing, chunking, embeddings (`text-embedding-3-small`, 1536-d) via gateway, pgvector HNSW + FTS, RRF fusion, pluggable reranker (default none), ACL filtering, lexical-only degraded mode, `/search`, RAG chat with citations (SSE). | Retrieval golden set: hybrid beats dense-only & lexical-only on Recall@10; ingestion resumable after failure; degraded mode tested. |
| **M4** | Observability baseline | OTel traces across API→Celery→gateway, Prometheus metrics, Grafana + Tempo (`observability` profile), Langfuse Cloud export with redaction + per-tenant content mode, `/v1/observability/summary`. *(Pulled early so later milestones are debuggable.)* | Single trace for a chat request across processes; dashboards show cost/latency per tenant & model; app runs normally with Langfuse unreachable. |
| **M5** | Agents (LangGraph) + persistence | Agent definitions, `rag_qa` + `react_tools` templates, Postgres checkpointer, run lifecycle, event streaming with replay, heartbeat + reaper, cancel/retry, step/cost limits. | Kill-worker test: run resumes from checkpoint with no duplicated tool calls. |
| **M6** | MCP tools, guardrails & HITL | MCP server registry & sync, tool policies/risk levels, invocation idempotency, SSRF protections, input/output guardrails (PII, injection, schema), approval interrupts, approvals inbox API, expiry. | High-risk tool always pauses for approval; injection red-team set blocked at target rate; SSRF tests pass. |
| **M7** | Evaluation & regression | Eval datasets/cases, eval runner (Celery), scorers (retrieval metrics, LLM-judge faithfulness/relevance, agent task success), baseline comparison, CI smoke gate + nightly full run, Langfuse score export. | PR that degrades retrieval is blocked by CI. |
| **M8** | Minimal admin console | Next.js (shadcn/ui, generated client, BFF auth): Organization, Documents, Agents (incl. run timeline & RAG chat), Approvals, Usage, Observability screens (§6.6). Eval results shown as a simple table. | Playwright e2e for login → upload → chat → agent run → approve. |
| **M9** | Hardening & performance | Semantic cache, latency-based routing, load tests & tuning (HNSW params, pool sizes, worker concurrency), chaos scenarios, security review (OWASP API + LLM Top 10 checklist), runbooks. | Benchmark targets met or documented; chaos scenarios recover. |
| **M10** | Release & CD | Image publishing, staging/prod compose deploy, migration job, rollback procedure, README/demo script, architecture docs. | Tagged release deployable from scratch in < 15 min. |
| Stretch | | Google & Microsoft (Entra ID) SSO via OIDC, `plan_execute` agent, Nexus RAG exposed as MCP server, Helm chart / Kubernetes manifests, connectors (Google Drive/Confluence), custom roles, table partitioning, `halfvec` / embedding-space migration demo. | |

Rough sizing (one engineer + AI assistance): M0–M1 ~1 week, M2 ~1 week, M3 ~1.5 weeks, M4 ~0.5 week, M5 ~1.5 weeks, M6 ~1.5 weeks, M7 ~1 week, M8 ~1.5 weeks, M9–M10 ~1.5 weeks.

---

## 14. Deliberately Avoided (overengineering guardrails)

- Microservices, service mesh, API gateway product, Kubernetes (until there's a scaling reason).
- Separate vector database, Elasticsearch/OpenSearch (Postgres FTS + pgvector first; measure).
- Kafka / event sourcing.
- Temporal (LangGraph checkpoints + Celery + reaper suffice).
- LiteLLM Proxy as a separate service.
- GraphQL (REST + OpenAPI is simpler for this domain).
- User-uploaded arbitrary agent code.

---

## 15. Consistency Review (after applying final decisions)

Issues found while applying §0.1, and how they were resolved in this document:

| Issue | Resolution |
|---|---|
| Fallback `openai → anthropic` cannot apply to embeddings (Anthropic has no embeddings API; vectors from different models are incompatible anyway). | `embed-default` is single-provider; query-time outage → lexical-only degraded retrieval; ingestion retries (§6.2, §8). |
| Ollama as "local testing provider" vs. a fixed 1536-d vector column (local embedding models are typically 768/1024-d). | Ollama used for **chat only**; offline/CI retrieval tests use a deterministic fake 1536-d embedder (§0.1, §10). |
| Original plan suggested a local cross-encoder reranker → PyTorch in the worker image (multi-GB, high RAM). | Reranker pluggable, default off; optional ONNX model on a separate queue/profile (§6.1). |
| Presidio large spaCy model (~500 MB+) bloats image/RAM. | Pattern recognizers + `en_core_web_sm` by default (§6.5). |
| Self-hosted Langfuse profile listed in compose. | Removed; Langfuse Cloud only, optional and non-blocking (§1, §8, §12.2). |
| Trace backend was "Tempo/Jaeger" (ambiguous, two services). | Tempo only, viewed in Grafana (§1, §2.1). |
| Outbox vs. after-commit + reaper left undecided. | Decided: after-commit publish + reaper + idempotent tasks (§2.3). |
| File storage path "local volume / S3" in ingestion flow. | Always object storage via `ObjectStorage`; SeaweedFS in dev (§2.4, §6.7). |
| Observability screen in console had no backing API. | Added `/v1/observability/summary` + deep links (§5, §6.6). |
| Embedding model stored only as a string on collections. | `embedding_spaces` registry referenced by collections and chunks; migration runbook (§4.2). |
| SSO must not require schema rewrites later. | `password_hash` nullable; additive `user_identities` / `identity_providers` tables planned (§3.2). |
| K8s compatibility needed explicit rules (migrations on startup, singleton beat, local disk). | §12.1. |

## 16. Remaining Architectural Risks

| Risk | Impact | Mitigation / decision point |
|---|---|---|
| **Single embedding provider (OpenAI)** is a hard dependency for indexing and dense retrieval. | Ingestion stalls and retrieval quality drops during OpenAI outages. | Degraded lexical mode + retries now; a second embedding space (e.g., self-hosted model) can be added later via `embedding_spaces` if SLA demands it. |
| **Cross-provider behavioural drift** (OpenAI vs Anthropic) on tool calling / structured output. | Fallback "succeeds" but agent misbehaves. | Capability-matched routing; evals run on both providers; agent templates validated per provider in M5–M7. |
| **Data egress to Langfuse Cloud** (and to LLM providers). | Compliance/data-residency concerns for enterprise tenants. | Redaction default, per-tenant `metadata_only` mode, region choice; document in a data-flow/DPA note. |
| **pgvector at scale with multi-tenant filters.** | Recall/latency degradation at high chunk counts with many tenants. | Iterative scans, composite indexes, benchmarks in M9; partitioning or a dedicated vector store is the documented escape hatch. |
| **LangGraph checkpoint growth & version upgrades.** | Table bloat; incompatibility between graph versions and stored checkpoints after deploys. | Keep large data out of state; checkpoint retention job; pin `agent_version` per run and keep old graph versions runnable until their runs finish. |
| **LLM cost during development/CI** (evals, live smoke tests, LLM-judge). | Unexpected bills. | Fake providers by default; live tests gated by label/nightly with token caps; dev budget configured in the gateway itself. |
| **RabbitMQ + Redis both present** adds operational surface. | More to run/monitor. | Accepted for delivery guarantees; both are lightweight in compose; revisit if ops burden is real. |
| **Celery + asyncio friction** (Celery workers are sync by default; our services are async). | Event-loop handling bugs in tasks. | One well-tested `run_async` task wrapper with a per-worker-process event loop and DB engine; established in M0. |
| **Scope size for one engineer.** | Milestones slip. | Milestones are independently demoable; M8 kept minimal; stretch items explicitly out of MVP. |

## 17. M0 Readiness

Environment check (2026-11-21, this machine):

| Requirement | Status |
|---|---|
| Docker Engine + Compose v2 | ✅ Docker 24.0.7, Compose v2.23.3 (~47 GB RAM, 24 CPUs allocated to Docker) |
| Git | ✅ 2.41 (repository not yet initialized — M0 step 1) |
| Python 3.12 | ✅ 3.12.10 |
| Node.js (for M8, not needed in M0) | ✅ v20.10.0 / npm 10.2.3 |
| `uv` | ❌ Not installed — needed in M0 (`pip install uv` or the official installer). |
| OpenAI / Anthropic API keys | Not needed for M0 (needed from M2). |
| Langfuse Cloud keys | Not needed for M0 (needed in M4). |
| GitHub remote | Needed for CI to run on GitHub; CI config can be authored before the remote exists. |

**M0 is ready to begin** once approved. The only blocking prerequisite is installing `uv` (can be done as the first M0 step with your permission).

> **Update:** M0 was completed and committed (`fcba74a`). This section is kept as the historical
> readiness record.

---

## 18. M1 Detailed Design: Identity, Multi-Tenancy, RBAC, RLS, Audit (approved 2026-11-21)

This section is the binding design for M1. Where it refines earlier sections (§3, §4.1, §4.5, §5),
this section wins. Rationale is recorded in ADR-0011 (tenant context and RLS), ADR-0012 (tokens,
sessions, CSRF and API keys) and ADR-0013 (audit reliability).

### 18.1 Approved decisions

| # | Decision |
|---|---|
| D1 | Pre-authentication lookups use **narrowly scoped, read-only RLS capability policies**. There is **no `BYPASSRLS` role**, and the M0 database roles are unchanged. *Amendment (approved 2026-11-21, security fix found in step 2):* `bootstrap.sql` no longer grants on *existing* tables or sequences when re-run (its blanket `GRANT … ON ALL TABLES` silently undid migration least-privilege grants). Regression-tested. |
| D2 | **One role per membership.** `approver` is a separate system role (read permissions plus `approvals:decide`). Combinable roles are deferred. |
| D3 | Onboarding via **self-signup** (`NEXUS_SIGNUP_ENABLED`, **default `false` everywhere**, explicitly enabled in local `.env`), **invitations** (one-time token returned once to the inviter; no email delivery in M1) and the **CLI** (`nexus bootstrap-tenant`). |
| D4 | **Authorization is checked against the database on every request** (session, user, tenant, membership and role permissions in one indexed query). No Redis permission cache in M1; it is deferred to M9. |
| D5 | New tables `auth_sessions` and `invitations`. `audit_log.tenant_id` is nullable, and `outcome` and `request_id` are added. UUIDv7 keys come from a **pinned, maintained** library (`uuid-utils`, exact version locked in `uv.lock`). |
| D6 | The refresh token lives only in an **HttpOnly, Secure, SameSite=Strict** cookie. Refresh and logout are protected by a **signed double-submit CSRF token** (§18.6). Reuse detection is strict, with no grace window. |
| D7 | **Ed25519 (EdDSA) JWT** access tokens, a JWKS endpoint, and key rotation via a list of previous public keys (§18.9). |
| D8 | **API keys in M1**, with restricted roles and permissions (§18.7). |
| D9 | **Fail-closed rate limiting.** If Redis is unavailable, rate-limited endpoints return **503** (`Retry-After`) instead of allowing unthrottled attempts. |

### 18.2 Tenant context: the only way to touch the database

- `nexus.core.tenancy` is the **only** database entry point for application code. It offers two
  context managers:

  | Function | Purpose |
  |---|---|
  | `scoped_session(ctx: TenantContext)` | Opens a read-write transaction and calls `set_config('app.tenant_id', $1, true)` and `set_config('app.user_id', $2, true)` with bind parameters. These settings are **transaction-local**: they reset at COMMIT or ROLLBACK and can't leak through the connection pool. |
  | `preauth_session(lookup: PreauthLookup)` | Opens a `READ ONLY` transaction that sets **exactly one** `app.preauth_*` setting (§18.3). Writes are rejected by PostgreSQL itself. |

- **Enforcement** (refinement 5):
  1. **Import boundary.** import-linter forbids `nexus.modules.*`, `nexus.api.*` and `nexus.tasks.*`
     from importing `nexus.core.db` (engine and session factory) or `sqlalchemy.ext.asyncio`.
     `nexus.core.tenancy` re-exports the `AsyncSession` type for annotations.
  2. **Container.** The session factory is no longer a public `Container` attribute. The container
     exposes `container.db` (the tenancy gateway); the engine stays available only to core
     infrastructure such as the health check.
  3. **Runtime guard.** A SQLAlchemy `before_cursor_execute` listener on the runtime engine
     **raises `UnscopedDatabaseAccessError`** for any statement on a connection not marked by
     `scoped_session` / `preauth_session`. The marker is cleared when the transaction ends. The
     health check uses an explicit `infrastructure_probe()` scope that allows only `SELECT 1`.
  4. **Database.** Even if all of the above failed, RLS fails closed: no context means zero rows and
     rejected writes.
- **Pool-reuse tests** use a one-connection pool and check:
  - after commit, rollback and an exception, the next transaction sees empty settings and zero
    rows;
  - tenant B's transaction on the reused connection never sees tenant A's context.
- Celery: `tenant_task(name=...)` requires a `tenant_id` argument (validated as a UUID) and runs
  the task inside `scoped_session` with actor type `task`. A task without a tenant ID is rejected
  before any database access.

### 18.3 Pre-authentication lookups (refinement 1)

| Operation | Setting | Visible rows (SELECT only) | Precondition |
|---|---|---|---|
| Login | `app.preauth_email` | the `users` row with exactly that normalized email | none (the password is verified afterwards) |
| Tenant picker (login / invitation accept) | `app.preauth_user_id` | that user's **active** `memberships` and their `tenants` | requires a `VerifiedCredential` value, which only the password-verification or invitation-verification code can construct |
| Refresh | `app.preauth_refresh_token_hash` | the single `refresh_tokens` row with that SHA-256 hash | none (the hash is derived from the secret token) |
| API-key authentication | `app.preauth_api_key_prefix` | the single `api_keys` row with that prefix | none (the secret is compared afterwards in constant time) |
| Invitation accept | `app.preauth_invitation_token_hash` | the single `invitations` row with that hash | none |

Rules:
- Pre-auth clauses are **SELECT-only policies** and apply **only while `app.tenant_id` and
  `app.user_id` are both unset**. Setting a pre-auth value inside an authenticated transaction
  grants nothing.
- Pre-auth transactions are `READ ONLY`, set one setting each, and are never reused. The
  authenticated principal is created **only after** verification: Argon2 password check,
  refresh-token state checks, or a constant-time API-key hash comparison. All subsequent work then
  runs in a **new** `scoped_session` that re-reads and locks the authoritative row
  (`SELECT … FOR UPDATE`).
- Setting values are matched by **equality only**, never `LIKE`. Empty strings normalize to NULL.
  UUID settings pass through `nexus_ctx_uuid()`, which returns NULL for malformed input instead of
  raising.
- **Tests for malicious or incorrect values:**
  - wildcard strings (`%`, `*`), SQL-injection strings, empty, whitespace-only and very long values,
    malformed UUIDs;
  - a valid email or prefix belonging to another user;
  - pre-auth values set together with a tenant context;
  - a write attempted inside a pre-auth transaction;
  - a `preauth_user_id` set without verification (the code path is impossible, and the DB still
    returns only that user's own memberships).

### 18.4 Schema constraints (migrations `0002_identity`, `0003_audit`)

All primary keys are UUIDv7 generated in the application, and all timestamps are `timestamptz`.

| Table | Key constraints |
|---|---|
| `tenants` | `slug citext UNIQUE`, `CHECK slug ~ '^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$'`, reserved slugs rejected in the service, `status IN ('active','suspended')` |
| `users` | `email citext UNIQUE`, `CHECK email has '@' and length ≤ 320`, `password_hash NULL` (SSO-ready), `status IN ('active','disabled')` |
| `roles` | **`UNIQUE NULLS NOT DISTINCT (tenant_id, name)`** (PostgreSQL ≥ 15) so two global system roles can't share a name (refinement 2; a test inserts a duplicate global role as `nexus_owner` and expects a unique violation), `CHECK name ~ '^[a-z][a-z0-9_]{1,31}$'`, `rank smallint` used for escalation checks |
| `role_permissions` | `PK (role_id, permission)`, `CHECK permission ~ '^[a-z_]+:[a-z_]+$'` |
| `memberships` | `UNIQUE (tenant_id, user_id)`, `status IN ('active','revoked')`, trigger: `role.tenant_id IS NULL OR role.tenant_id = memberships.tenant_id` |
| `auth_sessions` | `UNIQUE (tenant_id, id)` (target for composite FKs), `expires_at` (absolute limit), `revoked_at`, `revoked_reason` |
| `refresh_tokens` | `token_hash bytea UNIQUE` (32 bytes), **composite FK `(tenant_id, session_id) → auth_sessions(tenant_id, id)`**, `used_at`, `replaced_by` |
| `invitations` | `token_hash bytea UNIQUE`, partial unique index `(tenant_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL`, same role-tenant trigger as memberships |
| `api_keys` | `prefix UNIQUE` (12 characters), `key_hash bytea`, role restricted to `developer`, `member` or `viewer` (trigger checks the role name) |
| `audit_log` (migration **0005**) | `id uuid` (UUIDv7; owner instruction, replacing the earlier `bigserial`), `tenant_id NULL` with FK to tenants, `created_at` **server-assigned only** (not app-insertable), `actor_type`/`actor_id` with identity CHECK, `session_id`, dotted `action`, `outcome IN ('success','failure','denied')`, `request_id` restricted to the X-Request-ID charset, `ip`, `user_agent`, `details jsonb` object ≤ 8192 bytes. Indexes: `(tenant_id, created_at DESC)`, `(tenant_id, action, created_at DESC)`, `(tenant_id, actor_id, created_at DESC)`, `request_id`, and NULL-tenant `created_at`. **Append-only triggers** reject UPDATE, DELETE and TRUNCATE for every role, the owner included. |

Foreign keys referencing tenant-owned parents are composite `(tenant_id, parent_id)`, because
foreign-key checks bypass RLS and could otherwise link rows across tenants. System roles and
permissions are seeded by the migration. `nexus_app` has **SELECT only** on `roles` and
`role_permissions`.

### 18.4a System roles, permission matrix and grants (as implemented in migration 0003)

**Migration numbering:** **0002** RLS helper functions, **0003** identity schema, **0004** restricts
`alembic_version` to the migration role, so audit becomes **0005**. The table and policy design is
unchanged.

System roles use fixed IDs (`00000000-0000-7000-8000-0000000001NN`) and are seeded by the
re-runnable `nexus_seed_system_roles()`. Re-running it converges the catalog: it upserts roles,
adds missing permissions and removes permissions no longer listed. Only the migration role may
execute it.

| Permission | owner (100) | admin (80) | developer (60) | member (40) | approver (30) | viewer (10) |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| `tenant:read`, `members:read`, `roles:read` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `tenant:update`, `members:manage`, `audit:read`, `billing:read` | ✓ | ✓ | | | | |
| `tenant:transfer_ownership` | ✓ | | | | | |
| `apikeys:manage`, `agents:manage`, `tools:manage`, `gateway:configure`, `evals:write`, `observability:read` | ✓ | ✓ | ✓ | | | |
| `documents:read`, `chat:use`, `agents:read` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `documents:write`, `agents:run`, `gateway:use`, `evals:read` | ✓ | ✓ | ✓ | ✓ | | |
| `approvals:decide` | ✓ | ✓ | | | ✓ | |

**Least-privilege grants:**
- The table-wide DML granted by `bootstrap.sql`'s default privileges is revoked for identity tables.
- `nexus_app` gets SELECT plus **column-level** INSERT and UPDATE on mutable columns only.
- It can never update:
  - `users.is_platform_admin`, `users.status`, `users.email`;
  - `tenants.status`, `tenants.plan`, `tenants.slug`;
  - `memberships.tenant_id`, `memberships.user_id`;
  - any token or key hash;
  - `api_keys.role_id`.
- No DELETE or TRUNCATE on any identity table, and no writes to `roles` or `role_permissions`.
- **Migration state (0004):** `nexus_app` has **no** privileges on `alembic_version` (not even
  SELECT; the app never reads it). Only `nexus_owner` can read or modify migration state, on fresh
  and upgraded databases alike. Downgrades never re-widen it, and a bootstrap re-run can't restore
  it (regression-tested).
- Because FORCE RLS also binds the table owner, `roles` and `role_permissions` carry a
  `TO nexus_owner` policy so migrations can maintain the catalog. The owner could already disable
  FORCE, so this grants nothing new.

**Membership-bound foreign keys:** `auth_sessions`, `invitations.invited_by` and
`api_keys.created_by` reference `memberships(tenant_id, user_id)`. The database refuses a session,
invitation or API key attributed to someone who isn't a member of that tenant.

### 18.5 RLS policy design

The helper functions are SQL, `STABLE` and inlineable:
- `nexus_ctx_uuid(name)` returns a UUID, or NULL when unset or malformed.
- `nexus_ctx_tenant()` and `nexus_ctx_user()` read the authenticated context.
- `nexus_preauth(name)` returns NULL unless *both* authenticated settings are unset.

Every table below has `ENABLE` + `FORCE ROW LEVEL SECURITY`. A table with no policy for an
operation denies that operation.

| Table | SELECT | INSERT (`WITH CHECK`) | UPDATE | DELETE |
|---|---|---|---|---|
| `tenants` | `id = tenant()` ∨ caller has an active membership (`user()` or `preauth user_id`) | `id = tenant()` | `id = tenant()` | — |
| `users` | `id = user()` ∨ member of `tenant()` ∨ `email = preauth(email)` ∨ `id = preauth(user_id)` | `id = user()` | `id = user()` | — |
| `memberships` | `tenant_id = tenant()` ∨ `user_id = user()` ∨ `user_id = preauth(user_id)` ∧ active | `tenant_id = tenant()` | `tenant_id = tenant()` | — |
| `roles`, `role_permissions` | `tenant_id IS NULL ∨ tenant_id = tenant()` | — (no grant) | — | — |
| `auth_sessions` | `tenant_id = tenant()` ∨ `user_id = user()` | `tenant_id = tenant() ∧ user_id = user()` | same as SELECT | — |
| `refresh_tokens` | `tenant_id = tenant()` ∨ `token_hash = preauth(refresh_token_hash)` | `tenant_id = tenant()` | `tenant_id = tenant()` | — |
| `invitations` | `tenant_id = tenant()` ∨ `token_hash = preauth(invitation_token_hash)` | `tenant_id = tenant()` | `tenant_id = tenant()` | — |
| `api_keys` | `tenant_id = tenant()` ∨ `prefix = preauth(api_key_prefix)` | `tenant_id = tenant()` | `tenant_id = tenant()` | — |
| `audit_log` | `tenant_id = tenant()` | `tenant_id = tenant()` ∨ (`tenant_id IS NULL` ∧ **no authenticated context**, i.e. `nexus_preauth_active()`) | — (no grant, plus trigger) | — (no grant, plus trigger) |

- Rows are deactivated through status or `revoked_at` columns, never deleted. DELETE and TRUNCATE
  are not granted on identity tables.
- The `user_id = user()` clauses expose only the caller's *own* memberships and sessions across
  tenants. These are needed for the tenant picker, `switch-tenant`, and revoking all sessions on
  password change.
- A catalog test fails CI if any table with a `tenant_id` column lacks `relrowsecurity` and
  `relforcerowsecurity`.
- **Threat-model boundary:** RLS protects against application bugs. It does not stop an attacker
  executing arbitrary SQL as `nexus_app`, who could call `set_config` themselves. Mitigation:
  parameterized queries only (enforced by review and the ruff `S608` rule).

### 18.6 CSRF contract (refinement 3)

- **Which requests are exposed to CSRF:** only `POST /v1/auth/refresh` and `POST /v1/auth/logout`
  read a cookie. Every other endpoint authenticates **only** through the `Authorization: Bearer`
  or `X-API-Key` header and **ignores cookies**, so it can't be forged cross-site.
- **How the browser gets the token:** login, signup, refresh, switch-tenant and invitation
  acceptance each return `csrf_token` in the JSON body **and** set it in a cookie readable by
  JavaScript:
  - deployed: `__Host-nexus_csrf`, `Secure; SameSite=Strict; Path=/`, no `HttpOnly`;
  - the cookie value equals the body value. The SPA keeps it in memory, and can re-read the cookie
    after a page reload.
- **Token format:**

  ```
  csrf = b64url(r) "." b64url(HMAC-SHA256(NEXUS_CSRF_SECRET, "csrf.v1." || session_id || "." || r))
  ```

  `r` is 32 random bytes. The token is bound to the session and rotated on every refresh.
- **Validation algorithm**, run on refresh and logout **before** any state change:
  1. The `X-CSRF-Token` header and the CSRF cookie are both present and equal (constant-time
     comparison).
  2. If `Origin` is present, it must be in `NEXUS_AUTH_ALLOWED_ORIGINS`. If `Sec-Fetch-Site` is
     present, it must be `same-origin`, `same-site` or `none`.
  3. Locate the session through the refresh cookie (pre-auth lookup); a missing or invalid refresh
     cookie returns 401.
  4. Recompute the HMAC for that session ID and `r` and compare in constant time.

  Any failure returns **403** (an RFC 9457 error) and writes the audit event `auth.csrf_failed`
  (independent transaction). No token state changes.
- **Refresh token:**
  - deployed cookie: `__Secure-nexus_refresh`, `HttpOnly; Secure; SameSite=Strict; Path=/v1/auth`;
  - it is never in a response body and **never accessible to JavaScript**;
  - the access token travels only in the JSON body and is kept in memory by the SPA.
- **Local vs deployed cookies:** `NEXUS_AUTH_COOKIE_SECURE` defaults to `true` and is **required
  to be `true` in staging/production** (validated at startup). Without `Secure`, the `__Host-` and
  `__Secure-` prefixes are dropped (they require it). Modern Chrome, Edge and Firefox accept Secure
  cookies on `http://localhost`. Set `false` only for plain-HTTP local tools that don't (e.g.
  Safari, raw HTTP test clients).

### 18.7 Authentication flows and API-key restrictions (refinement 4)

**Password-related flows:**
- Argon2id (OWASP parameters) with rehash on login.
- Passwords are 12–128 characters.
- An unknown email still runs a dummy hash verification, so timing doesn't reveal accounts.
- Error messages are generic ("invalid credentials").

**Access tokens:**
- EdDSA, 15-minute lifetime.
- Claims: `iss aud sub tid sid iat nbf exp jti`, plus the `kid` header.
- Validation pins the algorithm to EdDSA and rejects `none` and HS256 tokens.

**Refresh tokens:**
- 256-bit opaque values with a 7-day idle and 30-day absolute lifetime; rotated on use.
- Reuse of an already-used token revokes the whole session and writes the audit event
  `auth.refresh.reuse_detected` (independent transaction).

**Sessions:**
- `switch-tenant` creates a new session in the target tenant after checking membership, and
  revokes the old session.
- A password change revokes all of the user's other sessions in every tenant.
- Removing a membership or changing a role revokes that member's sessions in the tenant.

**API keys:**
- Sent in the `X-API-Key` header. Sending both a key and a bearer token returns 400.
- Effective permissions = role permissions **∩ an allowlist**. API keys **never** receive
  `apikeys:manage`, `members:manage`, `tenant:update`, `tenant:transfer_ownership` or `audit:read`.
- Key roles: `developer`, `member` or `viewer` only, and never above the creating user's rank.
- `last_used_at` is updated at most once per minute.

**Endpoint authentication classes** (declared per route; the default is user session only):

| Class | Endpoints (M1) |
|---|---|
| Public | `/healthz`, `/readyz`, `/.well-known/jwks.json`, `POST /v1/auth/signup`, `POST /v1/auth/login`, `POST /v1/invitations/accept` |
| Refresh cookie + CSRF | `POST /v1/auth/refresh`, `POST /v1/auth/logout` |
| **User session only** | `POST /v1/auth/switch-tenant`, `GET /v1/me`, `POST /v1/me/password`, `PATCH /v1/tenant`, `PATCH/DELETE /v1/members/{id}`, `/v1/invitations` (create/list/revoke), **all `/v1/api-keys` endpoints** (so a key can never create, rotate or revoke keys), `GET /v1/audit-log` |
| User session **or** API key | `GET /v1/tenant`, `GET /v1/members`, `GET /v1/roles`; later: data-plane endpoints (documents, search, chat, LLM, agent runs) as each milestone opts them in |

**Rate limiting (D9, fail-closed)** uses Redis fixed windows:

| Scope | Limit |
|---|---|
| Login, per normalized email | 5 failures per 15 minutes (temporary lock, never permanent) |
| Login, per IP | 30 attempts per minute |
| Signup, per IP | 5 per hour |
| Invitation accept, per IP | 10 per 15 minutes |

Exceeding a limit returns 429 with `Retry-After`. If Redis is unreachable, these endpoints return
**503** with `Retry-After` and the audit/log event `auth.rate_limiter_unavailable`. Refresh is not
rate-limited (the token gates it). Thresholds are configurable.

### 18.8 Audit reliability (refinement 6)

| Event class | Examples | Persistence | If the audit write fails |
|---|---|---|---|
| **State-changing security actions** | signup, login success, logout, session revoke, tenant switch, password change, tenant update, role change, member removal, invitation create/accept/revoke, API-key create/revoke | **Same transaction** as the action | The whole transaction rolls back and the request fails with 500. **The action never succeeds without its audit record.** |
| **Rejections and detections** | login failure, rate-limited, rate limiter unavailable, `authz.denied`, `auth.csrf_failed`, `auth.refresh.reuse_detected` | **Independent transaction** (it persists even though the request fails) | The rejection still stands (fail-closed). The event is emitted as an ERROR-level structured log `audit_write_failed` (metadata only) as a secondary record. For reuse detection, the session revocation and its audit share one transaction; if that fails, the request returns 503 and logs at CRITICAL. |

- `nexus_app` has SELECT and column-level INSERT (excluding `created_at`) on `audit_log`, so it is append-only.
  Triggers additionally block UPDATE, DELETE and TRUNCATE for every role (migration 0005).
- A tenant-scoped transaction cannot write NULL-tenant events, so events can't be hidden from
  tenant admins. NULL-tenant events require a transaction with no authenticated context.
  **Open item for the audit-service step:** `TenantDatabase` currently has no *writable*
  context-free scope (pre-auth is read-only). A narrowly scoped one, allowing only audit
  inserts, must be added and approved with the audit service.
- Recorded fields: actor type and ID, action, resource, outcome, request ID, IP, user agent, and a
  size-bounded `details`.
- A structlog processor redacts keys matching
  `password|token|secret|authorization|cookie|api_key|csrf` everywhere, and tests assert that raw
  tokens never appear in logs or audit details.

### 18.9 Configuration and operations (refinement 7)

| Variable | Default | Notes |
|---|---|---|
| `NEXUS_SIGNUP_ENABLED` | `false` | Local `.env.example` sets `true` explicitly. Compose passes `NEXUS_CONTAINER_SIGNUP_ENABLED` (default `false`). |
| `NEXUS_AUTH_COOKIE_SECURE` | `true` | Must be `true` when deployed (validated at startup). |
| `NEXUS_AUTH_ALLOWED_ORIGINS` | empty | Origin allowlist for the CSRF check (comma-separated). |
| `NEXUS_CSRF_SECRET` | required | At least 32 bytes, kept secret. Rotating it invalidates CSRF tokens; affected users log in again. |
| `NEXUS_JWT_SIGNING_KEY` | required | Base64-encoded PKCS#8 PEM Ed25519 private key, kept secret, **never committed**. |
| `NEXUS_JWT_KEY_ID` | required | `kid` of the active key. |
| `NEXUS_JWT_PREVIOUS_PUBLIC_KEYS` | `{}` | JSON `{kid: base64 PEM public key}` still accepted for verification. |
| `NEXUS_JWT_ISSUER`, `NEXUS_JWT_AUDIENCE` | `nexus`, `nexus-api` | |
| `NEXUS_ACCESS_TOKEN_TTL_SECONDS` | `900` | |
| `NEXUS_REFRESH_TOKEN_TTL_SECONDS` | `604800` | Idle lifetime. |
| `NEXUS_SESSION_MAX_AGE_SECONDS` | `2592000` | Absolute lifetime. |
| `NEXUS_INVITATION_TTL_SECONDS` | `604800` | |
| `NEXUS_RATE_LIMIT_*` | see §18.7 | |

**JWT key operations:**
- **Generation:** `nexus keys generate-jwt` prints a new `kid` plus base64 private and public keys.
  `scripts/generate_env.py` calls it for local `.env` files.
- **Rotation (no downtime):**
  1. Generate key B.
  2. Deploy with key B active and key A's public key in `NEXUS_JWT_PREVIOUS_PUBLIC_KEYS`.
  3. After at least the access-token lifetime plus 60 seconds, remove key A.

  Refresh tokens are opaque and unaffected.
- **Compromise or loss:**
  1. Deploy a new key **without** the old key in the previous-keys list. All access tokens become
     invalid, and clients transparently refresh.
  2. If refresh tokens may also be exposed, revoke all sessions with `nexus sessions revoke-all`
     (audited).

Private keys exist only in environment or secret stores. `.env` is git-ignored, and gitleaks runs in
pre-commit and CI.

### 18.10 API contracts (M1)

All endpoints are under `/v1` unless noted. Request bodies are validated with Pydantic, and errors
use RFC 9457. Responses never include password hashes, token hashes or refresh tokens. Lists use
cursor pagination (`?limit=&cursor=`).

| Endpoint | Request | Success | Notable errors |
|---|---|---|---|
| `POST /auth/signup` | `{email, password, full_name, organization_name, organization_slug}` | 201 `{access_token, token_type, expires_in, csrf_token, user, tenant}` + cookies | 404 when signup is disabled; 409 slug or email taken; 422; 429/503 |
| `POST /auth/login` | `{email, password, tenant_slug?}` | 200, same shape as signup, plus `tenants[]` | 401 invalid credentials; 403 no active organization or tenant suspended; 429/503 |
| `POST /auth/refresh` | cookie + `X-CSRF-Token` | 200 `{access_token, expires_in, csrf_token}` + rotated cookies | 401 invalid, expired or reused token (reuse revokes the session); 403 CSRF |
| `POST /auth/logout` | cookie + `X-CSRF-Token` | 204, cookies cleared | 401; 403 CSRF |
| `POST /auth/switch-tenant` | `{tenant_id}` | 200, same shape as login | 404 not a member (no existence leak); 403 tenant suspended |
| `GET /me` | — | `{user, tenant, role, permissions[], tenants[]}` | 401 |
| `POST /me/password` | `{current_password, new_password}` | 204 (other sessions revoked) | 401 wrong current password; 422 |
| `GET /tenant` · `PATCH /tenant` | `{name?, settings?}` | 200 tenant | 403 |
| `GET /members` | `?status=` | 200 `{items:[{membership_id, user:{id,email,full_name}, role, status}], next_cursor}` | 403 |
| `PATCH /members/{id}` | `{role}` | 200 member (sessions revoked) | 403 (escalation / self-change); 404; 409 last owner |
| `DELETE /members/{id}` | — | 204 (status revoked, sessions revoked; self-leave allowed) | 403; 404; 409 last owner |
| `POST /invitations` | `{email, role}` | 201 `{invitation, token}` (token shown once) | 403 role above inviter; 409 already a member or pending invite |
| `GET /invitations` · `DELETE /invitations/{id}` | — | 200 list (no tokens) · 204 | 403; 404 |
| `POST /invitations/accept` | `{token, password, full_name?}` (an existing user must supply their own current password) | 200, same shape as login (session in the inviting tenant) | 400 invalid, expired or used token (generic); 401 wrong password; 429/503 |
| `GET /roles` | — | 200 `[{id, name, description, permissions[]}]` | 403 |
| `GET /api-keys` · `POST /api-keys` · `DELETE /api-keys/{id}` | `{name, role, expires_at?}` | 200 list (prefix only) · 201 `{api_key, secret}` (shown once) · 204 | 403 (including any API-key principal); 422 role not allowed |
| `GET /audit-log` | `?action=&actor_id=&outcome=&from=&to=` | 200 `{items, next_cursor}` | 403 |
| `GET /.well-known/jwks.json` (root) | — | 200 JWKS (public keys only) | — |

### 18.11a Owner decisions U1–U6 (approved 2026-11-21)

| # | Decision |
|---|---|
| U1 | **Operator password-reset CLI** (`nexus users reset-password`). It runs only with local operator access, inside the deployment environment that holds the database credentials. **Passwords are never accepted as CLI arguments**; a hidden interactive prompt asks twice. The operator must name both the user (email) **and** a tenant where that user holds an active membership, and the command runs in that tenant's scoped context. It revokes **all** of the user's sessions and refresh tokens in every tenant and writes the audit event `auth.password_reset_by_operator` in the same transaction (if the audit write fails, nothing changes). Tests cover a missing or wrong user/tenant, a non-member, a non-interactive stdin, and audit failure. |
| U2 | Duplicate signup email or slug returns **409** in M1. **Account-enumeration risk accepted and documented**; mitigated by the signup rate limit and signup being disabled by default. The full fix (email verification) needs an email provider and is deferred. |
| U3 | Rate limits as proposed and configurable, but **no account lockout**: <ul><li>temporary throttling with **progressive delays**, so each further failure lengthens a short cool-down (capped);</li><li>combined per-email, per-IP and per-(email, IP) windows, so an attacker can't lock out a victim from other IPs and a single IP can't spray many accounts;</li><li>always-generic authentication errors;</li><li>a successful login resets that pair's counter;</li><li>fail-closed: if Redis is down, the endpoint returns 503.</li></ul> |
| U4 | `NEXUS_CSRF_PREVIOUS_SECRETS`: new CSRF tokens are **always signed with the current secret**. Previous secrets only *validate* existing tokens during a controlled rotation window, and validation with a previous secret re-issues a token signed with the current one. Runbook: add the old secret to the previous list → deploy the new current secret → wait at least the refresh idle lifetime (or accept that some users re-login) → remove the old secret. Secrets and CSRF tokens are never logged. |
| U5 | Platform-admin functionality is deferred. `is_platform_admin` grants nothing in M1, and NULL-tenant audit rows are not readable through the API. |
| U6 | `audit:read` stays excluded from API-key permissions in M1. |

### 18.11b Step 5 decisions (approved 2026-11-21)
- **Audit-only scope** approved with a table-level guard (any `INSERT INTO audit_log`); see
  ADR-0011.
- **Failed-login events** store the normalized email; see ADR-0013.
- **Rate-limit settings** (`NEXUS_RATE_LIMIT_*`) implement U3: per-IP rate, progressive
  per-(email, IP) delays, and a capped per-email soft throttle. Fail-closed with 503.
- **API-key authentication** isn't wired yet: `current_principal` rejects `X-API-Key`. It arrives
  with API-key management (step 7), together with the API-key principal path that already exists
  in `core.security.principal`.

### 18.11c Step 6: authorization (implemented 2026-11-22, ADR-0014)
- **Pure policy** in `core/security/authorization.py`; `require(permission, allow_api_key=False)`;
  session-only routes use `current_user_principal`. Denials are audited.
- **API-key principals** are now resolved (`X-API-Key`): format `nx_live_<prefix>_<secret>`,
  SHA-256 of the full key, constant-time comparison, per-request status and permission check.
  Key *management* endpoints are step 7.
- **Migration 0006** is the database backstop: no self role change, actor permission plus rank
  ceiling on memberships, invitations and API keys, and a last-owner rule serialized by a
  per-tenant advisory lock. This tightens the plan's "service layer" wording; nothing is relaxed.
- `change_member_role` / `remove_member` (service only) apply invariants, revoke the target's
  tenant sessions and audit in the same transaction.
- ~~Open for step 7: should API keys stay valid when their creator's membership is revoked?~~
  Decided in the step 6 closeout (§18.11d, ADR-0015): no.

### 18.11d Step 6 security closeout (2026-11-22, ADR-0015)
- **Elevated contexts audited.** Only three exist, all in `IdentityService`, and none mutates
  memberships or roles:
  - `auth.refresh` (rotate a token, or revoke its session on reuse);
  - `auth.logout` (revoke one session);
  - `auth.csrf_failure_audit` (one audit row).

  Each is reachable only after a refresh-token hash match, plus a session-bound CSRF HMAC for
  refresh and logout. No Celery task touches the database. `TenantContext` now *requires* a
  `SystemPurpose` for `SYSTEM`/`TASK`/`OPERATOR` and forbids a `user_id` on them. Adding a
  purpose requires a security review.
- **Gap closed (migration 0007).** 0006 skipped every actor check when `app.user_id` was empty.
  That covered system and task contexts, and also every API-key principal. The trigger
  functions now fail closed: an actorless transaction under `nexus_app` can't create, re-role,
  remove or reinstate a membership, or assign a role to an invitation or API key. Only members
  of the table's owner role (the migration role, which can disable triggers anyway) are exempt.
  The last-owner rule binds everyone. Migration 0006 itself is unchanged.
- **Policy: a removed member's API keys are revoked.** `remove_member` (including self-leave)
  revokes every active key the member created in that tenant, in the same transaction:
  - uses the existing `api_keys.created_by` → `memberships(tenant_id, user_id)` FK;
  - writes one `api_key.revoked` audit row per key, plus `revoked_key_count` on
    `member.removed`;
  - an audit or revocation failure rolls back everything.

  Other members' keys are untouched, and there is no key transfer. A 0007 trigger revokes on
  any other removal path, and revocation is final (`revoked_at` can't be cleared).
- Role changes do not revoke keys. A key's role is independent of its creator's role, and the
  0006/0007 rank check applies when a key is created.

### 18.11e Pre-step-7 hardening: session revocation is final (2026-11-22, ADR-0016)
- **Migration 0008** adds `trg_auth_sessions_revocation_final`. Once `auth_sessions.revoked_at` is
  set:
  - clearing it or `revoked_reason` is rejected (42501);
  - a repeated revocation is a no-op that keeps the original timestamp and reason.
- The rule binds every role, including the migration role, because it's an invariant. 0007's
  trusted-role exemption covers actor checks only.
- No application code changed: logout, refresh-reuse detection, tenant switch, password change
  and membership changes already revoke only active sessions.

### 18.11f Step 7: management API and operator reset (implemented 2026-11-22, ADR-0017)
- **Endpoints** as in §18.10 (tenant, members, roles, invitations incl. accept, API keys, audit
  log), with the §18.7 authentication classes. API keys only reach `GET /tenant`, `/members` and
  `/roles`.
- **Migration 0009:**
  - joining a tenant (or rejoining it) as an active member requires an invitation for exactly
    that role, accepted by the same user in the same transaction (or being a new tenant's
    founding owner);
  - invitations: accepted and revoked are final; acceptance only by the invited email before
    expiry; revocation needs authority over the invited role.
- **Migration 0010 (security review):** acceptance also requires proof of the raw token
  (`app.invitation_token`, checked as `sha256 = token_hash` and cleared after use), so a
  context that merely claims to be the invitee can't accept.
- **Lists:** cursor pagination (`limit` 1–100, opaque `cursor`). Malformed input returns 422.
- **Operator reset:** `nexus users reset-password --email --tenant`. Prompted password; the
  target user's own self-scope (no new elevated context); hash update, all-session revocation
  and the audit event in one transaction.
- **New settings:** `NEXUS_RATE_LIMIT_INVITATION_ACCEPT_PER_WINDOW` (10) and
  `NEXUS_RATE_LIMIT_INVITATION_ACCEPT_WINDOW_SECONDS` (900).

### 18.11g Step 8: tenant tasks and operator CLI (implemented 2026-11-22, ADR-0018)
- **`@tenant_task` / `enqueue_tenant_task`** (`nexus/tasks/tenancy.py`):
  - **enqueue:** the tenant comes only from the server-resolved principal, the task's declared
    permission is checked, and identity or context payload keys are refused;
  - **execution:** a canonical tenant UUID before any database access; the tenant must exist and
    be active; a fresh `TenantContext(tenant, TASK, purpose)` per transaction, never a user;
  - **failures:** rejections are dead-lettered and audited (`task.rejected`), transient errors
    retry with backoff, and an optional `idempotency_key` gives a per-tenant Redis lock and
    replay.
- **Reference task:** `nexus.tenant.diagnostic` (read-only).
- **New purposes** `task.tenant_diagnostic` and `operator.session_revocation`. Every purpose is
  bound to one actor type.
- **CLI:**
  - `nexus bootstrap-tenant`: founding owner through 0009's founding path, one transaction,
    audited, safe reruns;
  - `nexus sessions revoke-all --tenant <id> (--email | --yes)`: one tenant per run, operator
    context, audited;
  - `nexus keys generate-jwt`.
- **§18.9 amendment:** "revoke all sessions" means `revoke-all` for each affected tenant id. A
  fleet-wide sweep needs platform tooling (U5, deferred).
- No migration.

### 18.11 Delivery order

1. Dependencies, settings, `core/tenancy` (scoped and pre-auth sessions, runtime guard), helper
   functions migration.
2. Migration 0002 with identity tables, policies, grants and seeds. RLS catalog, isolation,
   pre-auth and pool-reuse tests.
3. Migration 0003 for audit, the audit service with transaction semantics, and log redaction.
4. Security primitives: Argon2, JWT and JWKS, refresh tokens with rotation and reuse detection,
   CSRF, the rate limiter.
   *As implemented (owner-scoped step 4):* `core/security/`:
   - `principal.py`: immutable, server-resolved principal; API keys lose forbidden permissions;
   - `passwords.py`: Argon2id with NFKC normalization, dummy-hash timing mitigation, and
     `VerifiedCredential` issuance;
   - `tokens.py`: EdDSA-only keyring with rotation, header hardening, typed claims and a JWKS
     document builder;
   - `redaction.py`: key- and pattern-based, non-destructive, wired into logging;
   - `permissions.py`: the catalog, checked against the database seed.

   Refresh-token rotation and reuse detection, CSRF tokens and the rate limiter move to the steps
   that build their services (5 and 6).
5. Auth endpoints: signup, login, refresh, logout, switch-tenant, me, password.
6. RBAC: permission catalog, principal resolution (user session or API key), `require()`.
7. Tenant, member, invitation, role, API-key and audit endpoints with their invariants.
8. `tenant_task`, plus the CLI commands `bootstrap-tenant`, `keys generate-jwt` and
   `sessions revoke-all`.
9. Compose, environment and documentation updates.
10. Full regression (M0 and M1), ruff, strict mypy, import-linter, pre-commit, and the security
    review.

**Out of scope for M1:** SSO, MFA, custom roles, email delivery and email-based password reset,
the Redis permission cache, CORS middleware and the frontend (M8), platform-admin endpoints, and
anything from M2 onward.
