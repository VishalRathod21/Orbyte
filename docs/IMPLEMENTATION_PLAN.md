# Nexus AI — Implementation Plan & System Architecture

> Status: **v1.2 — M0 (Foundations) implemented.** v1.2 amends decision #7 (local object store: SeaweedFS instead of MinIO; see §0.1 and ADR-0007).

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
- Each request/task opens a transaction and runs `SET LOCAL app.tenant_id = :tid`. If unset, `current_setting` errors → queries fail closed.
- App connects as `nexus_app` role (no `BYPASSRLS`, not table owner). Migrations run as a separate `nexus_owner` role. A narrow `nexus_admin` path (platform operators) is explicit and audited.
- Application code *also* filters by tenant (defence in depth; also lets the planner use composite indexes `(tenant_id, …)`).
- Celery tasks always receive `tenant_id` and set the context before touching data; a decorator `@tenant_task` enforces this.
- Redis keys, cache keys, Langfuse metadata and file storage paths are all namespaced by `tenant_id`.

### 3.2 Authentication
- **Users:** email + password (Argon2id), short-lived access JWT (15 min, signed with rotating asymmetric keys, `kid` header) + opaque refresh token (hashed in DB, rotated on use, reuse detection revokes the family). Refresh token in `HttpOnly; Secure; SameSite=Strict` cookie for the web console.
- **Machine clients:** API keys `nx_live_<prefix>_<secret>`; only a SHA-256 hash + prefix stored; scoped to tenant + role + optional expiry.
- **Stretch:** Google and Microsoft (Entra ID) enterprise SSO via OIDC, per tenant. The MVP schema avoids blocking it: `users.password_hash` is nullable, and a future `user_identities(user_id, provider, subject, tenant_id)` table + `identity_providers(tenant_id, provider, client_id, encrypted_secret, allowed_domains)` can be added without changing existing tables.
- A user may belong to multiple tenants; the active tenant is selected at token issuance (`tid` claim) — never taken from a client-supplied header alone.

### 3.3 RBAC
- System roles per tenant: `owner`, `admin`, `developer`, `member`, `viewer`, `approver` (approver composable with others). Custom roles later.
- Permissions are strings, e.g. `documents:write`, `agents:run`, `approvals:decide`, `billing:read`, `tools:manage`, `gateway:configure`.
- Enforced via FastAPI dependency: `Depends(require("agents:run"))`. Permissions resolved once per request and cached in Redis (short TTL, invalidated on role change).
- **Document-level ACL** in knowledge: collections have visibility (`tenant`, `restricted`) + allowed role/group list; retrieval filters chunks by the caller's principal *inside the SQL query* (never post-filter in Python after the LLM sees it).

---

## 4. Database Schema (initial)

Conventions: UUIDv7 primary keys (time-ordered, index-friendly), `tenant_id uuid not null` on all tenant tables, `created_at/updated_at timestamptz`, soft delete only where business-required (`deleted_at`), JSONB for extensible `metadata`.

### 4.1 Identity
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
| **M1** | Identity, tenancy & RBAC | Tenants, users, memberships, roles/permissions, login/refresh/logout, API keys, RLS on all tables, tenant context middleware & `@tenant_task`, audit log, isolation test harness. | Isolation suite passes; RBAC enforced on all routes; refresh token reuse detection tested. |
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
