# Configuration reference

All application settings are environment variables prefixed `NEXUS_`, parsed and validated at
startup by `nexus.core.config.Settings`; invalid or missing required values stop the process
immediately with a clear error. Secrets are stored as `SecretStr` and never logged.

**Sources, in priority order:**
1. Real environment variables. This is how containers get their settings: compose sets them
   explicitly per service.
2. `backend/.env`, then the repository-root `.env`. Used for host-based development only, and
   resolved relative to the working directory `./backend`.
3. Defaults below.

Generate a local `.env` with random secrets: `uv run --project backend python scripts/generate_env.py`. `.env` is
git-ignored and must never be committed.

## Application settings (`Settings`): api, worker, beat

| Variable | Required | Default | Description |
|---|---|---|---|
| `NEXUS_ENV` | no | `local` | `local`, `ci`, `staging`, `production`. Staging/production disable `/docs` and `/openapi.json` and require JSON logs. |
| `NEXUS_SERVICE_NAME` | no | `nexus` | Used as the PostgreSQL `application_name`. |
| `NEXUS_LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |
| `NEXUS_LOG_FORMAT` | no | `json` | `json` (required when deployed) or `console` (local readability). |
| `NEXUS_API_HOST` | no | `127.0.0.1` | Bind address for `nexus api` (`0.0.0.0` in containers). |
| `NEXUS_API_PORT` | no | `8000` | Bind port for `nexus api`. |
| `NEXUS_API_SHUTDOWN_GRACE_SECONDS` | no | `20` | Graceful-shutdown window for in-flight requests on SIGTERM. |
| `NEXUS_READINESS_TIMEOUT_SECONDS` | no | `3.0` | Per-dependency timeout in `/readyz` (checks run concurrently). |
| `NEXUS_DATABASE_URL` | **yes** | — | Runtime DB URL as the least-privileged **`nexus_app`** role. Must use `postgresql+asyncpg://`. Secret. |
| `NEXUS_DATABASE_POOL_SIZE` | no | `10` | SQLAlchemy pool size per process. |
| `NEXUS_DATABASE_MAX_OVERFLOW` | no | `10` | Extra connections allowed above the pool size. |
| `NEXUS_DATABASE_POOL_TIMEOUT_SECONDS` | no | `10.0` | How long to wait for a pooled connection. |
| `NEXUS_DATABASE_STATEMENT_TIMEOUT_MS` | no | `30000` | Per-connection `statement_timeout` (the role also sets 30s server-side). |
| `NEXUS_REDIS_URL` | **yes** | — | Redis for cache, rate limits, locks and pub/sub, e.g. `redis://:pw@host:6379/0`. Secret. |
| `NEXUS_CELERY_BROKER_URL` | **yes** | — | RabbitMQ AMQP URL, e.g. `amqp://user:pw@host:5672//`. Secret. |
| `NEXUS_CELERY_RESULT_BACKEND` | **yes** | — | Celery result backend (Redis, separate DB index), e.g. `redis://:pw@host:6379/1`. Secret. |
| `NEXUS_CELERY_RESULT_EXPIRES_SECONDS` | no | `86400` | Task result retention. |
| `NEXUS_S3_BUCKET` | **yes** | — | Object storage bucket (one per environment; tenants use key prefixes). |
| `NEXUS_S3_REGION` | no | `us-east-1` | S3 region. |
| `NEXUS_S3_ENDPOINT_URL` | no | unset | S3 endpoint. **Unset for AWS S3**; `http://seaweedfs:8333` in compose, `http://localhost:8333` on host. |
| `NEXUS_S3_PUBLIC_ENDPOINT_URL` | no | = endpoint | Endpoint used in **presigned URLs** handed to clients (browsers can't resolve `seaweedfs`). |
| `NEXUS_S3_ACCESS_KEY_ID` | no* | unset | S3 access key. *Set together with the secret, or leave both unset to use the default AWS credential chain (IAM role / IRSA). Secret. |
| `NEXUS_S3_SECRET_ACCESS_KEY` | no* | unset | S3 secret key. Secret. |
| `NEXUS_S3_FORCE_PATH_STYLE` | no | `true` | Path-style addressing (required by most S3-compatible servers). |
| `NEXUS_S3_PRESIGN_TTL_SECONDS` | no | `900` | Default presigned URL lifetime (max 7 days). |
| `NEXUS_QDRANT_URL` | no | unset | Qdrant REST URL (ADR-0022), `scheme://host[:port]` only. Unset = no vector store and no Qdrant readiness check. `http://qdrant:6333` in compose (api and worker only); **`https://` required in staging/production**. Host-run backends leave it unset (Qdrant has no host port). |
| `NEXUS_QDRANT_API_KEY` | with URL | unset | This process's Qdrant key, ≥ 16 bytes: the **read-only** key for the api, the **admin** key for the worker. Never both in one process. Secret. |
| `NEXUS_QDRANT_ACCESS` | with URL | unset | `read_only` or `admin`: the declared role of that key. The api refuses to start with `admin`, the worker with anything but `admin`. A configuration label only; the deployed keys' real permissions are proven by `scripts/verify_qdrant_deployment.sh`. |
| `NEXUS_QDRANT_TIMEOUT_SECONDS` | no | `5` | Qdrant client request timeout (integer seconds). Readiness is additionally bounded by `NEXUS_READINESS_TIMEOUT_SECONDS`. |
| `NEXUS_LLM_MODELS_FILE` | no | unset | Path to the operator's model routes file (TOML, ADR-0024; example in `deploy/llm/models.example.toml`). Unset = no models (every alias is 404). A bad file stops the API at startup. The `fake` provider is refused in staging/production. |
| `NEXUS_LLM_GROQ_API_KEY` | no | unset | Groq API key, ≥ 8 bytes. Unset = Groq routes answer 503. Secret; read only from this variable (a bare `GROQ_API_KEY` is ignored). Sent only to the fixed endpoint `https://api.groq.com/openai/v1/chat/completions`. |
| `NEXUS_LLM_GEMINI_API_KEY` | no | unset | Gemini API key, ≥ 8 bytes. Unset = Gemini routes answer 503. Secret; read only from this variable. Sent only to the fixed endpoint `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`. |
| `NEXUS_LLM_REQUEST_TIMEOUT_SECONDS` | no | `60` | Total deadline for one chat request, including the single permitted retry. Maximum 60. A route's own `timeout_seconds` (1–600, models file, G2.13) overrides it for that route. |
| `NEXUS_LLM_CONNECT_TIMEOUT_SECONDS` | no | `5` | Time allowed to connect to a provider. Maximum 30. |
| `NEXUS_LLM_QUALITY_MAX_CONCURRENT_PER_WORKSPACE` | no | `1` | Quality-tier requests in flight per workspace (1–64), enforced in Redis across API processes. Beyond it: 429 `quality_concurrency_limited` (G2.13, ADR-0035). |
| `NEXUS_LLM_QUALITY_REQUESTS_PER_DAY_PER_WORKSPACE` | no | `200` | Admitted quality-tier requests per workspace per UTC day (0 = no quota). Beyond it: 429 `quality_quota_exceeded`. Standard routes are never counted. |
| `NEXUS_LLM_MAX_CONCURRENT_REQUESTS` | no | `16` | Provider calls in progress per API process (1–1024). Beyond it requests get 503 `gateway_saturated`; nothing is queued. |
| `NEXUS_INGEST_CHUNK_SIZE` | no | `1200` | Characters of normalized text per chunk when a document is ingested (200–8000; ADR-0025). A document keeps the value of its first attempt. Read by the worker. |
| `NEXUS_INGEST_CHUNK_OVERLAP` | no | `150` | Characters repeated between neighbouring chunks, at most half of `NEXUS_INGEST_CHUNK_SIZE`. |
| `NEXUS_INGEST_RANGE_CHUNKS` | no | `512` | Chunks indexed per task (64–100000, G3.5 C, ADR-0038). A larger document is prepared by its first task, then screened and indexed in checkpointed ranges chained on the `ingest_bulk` queue, so a small upload waits at most one bulk task (the whole-document screening or one range) behind it and a retry resumes at the last checkpoint. Read by the ingest-worker. |
| `NEXUS_EMBEDDING_PROVIDER` | no | unset | Which embedder this process uses (ADR-0026): unset = it does not embed; `fastembed` = the pinned local model `BAAI/bge-small-en-v1.5` (CPU, batches of at most 8: fixed in code; threads from `NEXUS_EMBEDDING_THREADS`); `fake` = deterministic word hashing for tests and local development, refused in staging/production. Set only on the api and the ingest-worker; `nexus worker` refuses it with any arguments other than `--queues=ingest,ingest_bulk --pool=threads --concurrency=1`. No other provider, no fallback. |
| `NEXUS_EMBEDDING_THREADS` | no | `4` | ONNX Runtime threads per embedding call (1-32, G3.5 C). 8 was about 1.5x faster than 4 on the 16-thread workstation with the same memory; not validated on the laptop, so raise it only after measuring on the target host. |
| `NEXUS_RAG_MODEL_ALIAS` | no | unset | Gateway alias used by `POST /v1/rag/query` for answers when a request names none (ADR-0027). Unset = retrieval only (`answer.status = not_generated`). |
| `NEXUS_RAG_CONTEXT_MAX_CHARS` | no | `12000` | Characters of retrieved chunk text sent to the model per question (2,000–48,000; whole chunks only). |
| `NEXUS_RAG_MAX_OUTPUT_TOKENS` | no | `512` | Answer output cap requested from the gateway (16–8192); the route's own cap still applies. |
| `NEXUS_RAG_MIN_SCORE` | no | `0` | Chunks scoring below this cosine similarity are not used (−1 to 1; 0 = no filter). Kept at 0 by the G2.5 evaluation: relevant and irrelevant scores overlap (ADR-0028, docs/rag-evaluation.md). Raise it only after calibrating on representative data. |
| `NEXUS_JUDGE_MODEL_ALIAS` | no | unset | Shadow judge (ADR-0040): a **local, standard-tier** alias from `NEXUS_LLM_MODELS_FILE`. Unset = no judge. Set on the ingest-worker (publishes the task) and the general worker (runs it; also needs the models file and `NEXUS_LLM_OLLAMA_URL`). Records counts only; never changes a document, its trust or an answer. An external or quality alias is refused and logged. See `deploy/compose/judge.override.example.yml`. |
| `NEXUS_JUDGE_TIMEOUT_SECONDS` | no | `300` | Wall-clock limit for judging one document (5–1800). On timeout nothing is recorded. |
| `NEXUS_RAG_SECOND_HOP` | no | `true` | A second, deterministic retrieval search per question from the best passage's bridging sentence (docs/rag.md). Its passages are added after the first search's `limit` results (at most three extra in total), never in place of them. `false` turns it off. Read by the api. |
| `NEXUS_RAG_LEXICAL` | no | `true` | PostgreSQL full-text search for the question's exact words (names, identifiers), adding passages of documents the vector search missed, for the question and for the second hop (migration 0019, docs/rag.md). `false` restores vector search only. Read by the api. |
| `NEXUS_RAG_TEMPERATURE` | no | unset | Sampling temperature for answers, sent only to routes with `temperature = true` (0–2). Unset = the provider's default; evaluations use 0 (ADR-0029). |
| `ORT_DISABLE_TELEMETRY` | no | `1` | ONNX Runtime's own switch. Nexus defaults it to `1` (in the image and when `nexus` is imported) because ONNX Runtime otherwise contacts Microsoft's telemetry collector (ADR-0029). Leave it at `1`. |
| `NEXUS_EMBEDDING_CACHE_DIR` | with `fastembed` | unset | Absolute path of the model cache filled by `nexus embedding-model pull` (Compose: `/models/fastembed` on the `embedding_models` volume, read-only at runtime). Files are verified against pinned SHA-256 digests before loading; nothing is ever downloaded at runtime. |
| `NEXUS_EDGE_KEY` | no | unset | Cloud demo. At least 32 bytes. When set, every request except `GET /healthz` must carry it in the `X-Nexus-Edge-Key` header, or is answered 403 `edge_key_required`. For hosts where the API has a public address of its own next to the reverse proxy's (deploy/cloud-demo): only the proxy holds the key. With a valid key, `X-Nexus-Edge-Client` (an IP address) becomes the request's client address, used for sign-in limits and audit records; without the key nobody can supply it. Unset: no check (the Compose stacks, where the API has no public address). |
| `NEXUS_METRICS_TOKEN` | no | unset | Bearer token for `GET /metrics` (Phase 4, ADR-0043). Unset: open locally, 404 in staging and production. |
| `NEXUS_TASK_LOCK_LEASE_SECONDS` | no | `60` | Lease of the lock held by agent runs, approval resumes and evaluations (F1 fix), 5–300. The executing worker renews it every lease/4; after a worker crash, the redelivered task resumes the work once the lease has lapsed. Shorter means faster recovery but more Redis writes, and less tolerance of a stalled worker (it stops its own work after lease/2 without a renewal). Read by the agent-worker. |
| `NEXUS_PURGE_DATABASE_URL` | retention-worker / `nexus retention` only | – | Milestone 4.1. `postgresql+asyncpg://nexus_purge:...`: the purge role (EXECUTE on the purge functions of migration 0028, no table privileges). Set it **only** for the retention-worker and the operator CLI; the gateway refuses any other role. The API and other workers never receive it. |
| `NEXUS_RETENTION_SWEEP_INTERVAL_SECONDS` | no | `3600` | Milestone 4.1. How often the retention sweep runs (a scheduled job since Milestone 5), 0–86,400 (0: no schedule; `nexus retention sweep` still works). Also the recovery point of the deletion ledger. Read by the general worker (the scheduler tick builds the job definitions; with `NEXUS_SCHEDULER_TICK_SECONDS=0`, by beat). |
| `NEXUS_RETENTION_LEDGER_BUCKET` | retention-worker | – | Milestone 4.1 closure. The deletion ledger's **own** bucket (refused if it equals `NEXUS_S3_BUCKET`). Local Compose default `nexus-retention-ledger`, created by `seaweedfs-init`; production: a bucket on the independent ledger store. |
| `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID` / `NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY` | retention-worker | – | Its own S3 identity, scoped to the ledger bucket only (refused if it equals the document identity). Compose passes `S3_LEDGER_ACCESS_KEY` / `S3_LEDGER_SECRET_KEY`. |
| `NEXUS_RETENTION_LEDGER_ENDPOINT_URL` | **staging/production** | local/ci: `NEXUS_S3_ENDPOINT_URL` | Final follow-up. The ledger's **own** S3-compatible service, an independent failure domain (another provider, account or region). Deployed: required, https, and refused at startup if it equals the document storage endpoint (or AWS S3's endpoint in the documents' region): no fallback. A second bucket on the document storage server is not independent. |
| `NEXUS_RETENTION_LEDGER_REGION` | no | `NEXUS_S3_REGION` | Final follow-up. The ledger store's region. |
| `NEXUS_RETENTION_LEDGER_FLUSH_INTERVAL_SECONDS` | no | `60` | How often the ledger flush runs (0–3600; 0: only after purges). A scheduled job since Milestone 5; read by the general worker (with `NEXUS_SCHEDULER_TICK_SECONDS=0`, by beat). |
| `NEXUS_SCHEDULER_TICK_SECONDS` | no | `15` | Milestone 5. Beat publishes only a tick this often (0–300); the tick claims due jobs from the database schedule (`scheduled_jobs`). `0`: the legacy beat schedule publishes the retention jobs directly (no persisted state, no task recovery). Read by beat and the worker. |
| `NEXUS_SCHEDULER_DISPATCH_LEASE_SECONDS` | no | `120` | Milestone 5. A claimed job run whose message has not started within this is `lost`, and the job is claimed again (10–3600; also the job message's broker expiry). Read by the worker. |
| `NEXUS_TASK_RECOVERY_INTERVAL_SECONDS` | no | `60` | Milestone 5. How often the task reconciler runs (a scheduled job, 0–3600; 0: never). Read by the worker. |
| `NEXUS_TASK_RECOVERY_BATCH` | no | `100` | Milestone 5. Stranded tasks handled per reconciler pass (1–1000). |
| `NEXUS_TASK_RECOVERY_AGENT_QUEUED_SECONDS` / `_AGENT_STALE_SECONDS` / `_EVAL_QUEUED_SECONDS` / `_EVAL_STALE_SECONDS` / `_DOC_PENDING_SECONDS` / `_DOC_STALE_SECONDS` | no | `120` / `300` / `120` / `1800` / `600` / `900` | Milestone 5. When a database task counts as stranded: an agent run queued, or running without a heartbeat; an evaluation queued, or running without a scored case; an ingestion pending, or processing without progress. Lower bounds (also enforced in the database): 30 / 60 / 30 / 300 / 60 / 300. Keep `_AGENT_STALE_SECONDS` well above `NEXUS_TASK_LOCK_LEASE_SECONDS`, so a crashed worker's redelivery always gets the first chance. |
| `NEXUS_TASK_RECOVERY_MAX_ATTEMPTS` | no | `5` | Milestone 5. Counted re-publications of one stranded state before the terminal outcome (`recovery_exhausted`), 1–20. Deferrals (queue backlog, no consumer) and refused publishes are not counted. |
| `NEXUS_TASK_RECOVERY_BACKOFF_SECONDS` / `_BACKOFF_MAX_SECONDS` | no | `60` / `1800` | Milestone 5. Backoff between counted attempts: doubling from the base, capped. |
| `NEXUS_TASK_RECOVERY_MAX_TOTAL_ATTEMPTS` | no | `20` | Milestone 5. Ceiling on re-publications of one target across all its stranded states. |
| `NEXUS_RETENTION_BATCH_SIZE` | no | `500` | Milestone 4.1. Records per class and workspace in one sweep transaction, 1–5,000 (each class runs at most 20 batches per sweep). Read by the retention-worker. |
| `NEXUS_EVAL_BATCH_CASES` | no | `10` | Cases scored per evaluation task (Milestone 2), 1–25. A run is a chain of batches of this size; the first batch lowers it for a slow model route so that a batch of timeouts fits 20 minutes, and the run keeps that size. Smaller batches let queued agent runs in more often. Read by the agent-worker. |
| `NEXUS_AGENT_APPROVAL_TTL_SECONDS` | no | `86400` | How long a tool call waits for a human decision (Phase 7, ADR-0046), 60–604,800. Then the request expires and the run ends `timed_out` (`approval_expired`). Read by the agent-worker. |
| `NEXUS_MCP_SERVERS_FILE` | no | unset | Operator-declared MCP tool servers, TOML (Phase 6, ADR-0045; example `deploy/mcp/servers.example.toml`). Read by the api, the agent-worker and the agent-resume-worker; a bad file fails startup. Unset: no registered tools. Tokens come from `NEXUS_MCP_*` variables named in the file. |
| `NEXUS_AGENT_MAX_ACTIVE_RUNS_PER_WORKSPACE` | no | `3` | Queued, running or waiting agent runs per workspace (Phase 5, ADR-0044), 1–100. A start beyond it: 429 `agent_run_limit`. Read by the api. |
| `NEXUS_LLM_REQUESTS_PER_DAY_PER_WORKSPACE` | no | `0` | Model requests per workspace per UTC day, all routes (ADR-0041). `0` = no limit. Beyond: 429 `workspace_quota_exceeded`. Fails closed (503) when set and Redis is unreachable. Read by the api. |
| `NEXUS_LLM_CIRCUIT_FAILURE_THRESHOLD` | no | `5` | Consecutive provider outages before that provider's circuit opens (1–100, ADR-0041). Per API process. |
| `NEXUS_LLM_CIRCUIT_COOLDOWN_SECONDS` | no | `30` | How long an open circuit refuses requests before one probe (1–600). |
| `NEXUS_LLM_OLLAMA_URL` | no | unset | The local Ollama server (G2.7, ADR-0030). Only `http://ollama`, `http://localhost`, `http://127.0.0.1` or `http://[::1]` with an optional port; anything else stops startup. No key. Unset = `ollama` routes answer 503. Compose sets `http://ollama:11434` in `ollama.override.yml`. |
| `NEXUS_LLM_OLLAMA_NUM_CTX` | no | `8192` | Context window requested from Ollama on every call (2048–131072). Ollama's own default is smaller and truncates silently. Memory grows with it: about 0.5 GiB less at 4096 for `llama3.2:3b`. |
| `NEXUS_LLM_OLLAMA_NUM_THREAD` | no | unset | Inference threads requested from Ollama on every call (1–256; M7.2 F-7). Unset = not sent, Ollama decides. Ollama sizes its runner from the host's CPU count, not the container's cpuset, so a pinned Ollama is oversubscribed (12 threads on 2 CPUs: every call timed out). Set it to the number of CPUs Ollama may use, with the same value on api, agent-worker and agent-resume-worker (a different value makes Ollama reload the model). `public-demo.override.yml` sets it from `NEXUS_OLLAMA_NUM_THREAD`, default 2. |
| *(no external provider URL setting)* | – | – | External provider endpoints are constants in the code (ADR-0024). Variables such as `NEXUS_LLM_GROQ_BASE_URL` do not exist and are ignored if set. The only LLM URL setting is the local-only `NEXUS_LLM_OLLAMA_URL`. |

### Authentication and sessions (M1; plan §18.9, ADR-0012)

| Variable | Required | Default | Description |
|---|---|---|---|
| `NEXUS_SIGNUP_ENABLED` | no | `false` | Self-signup endpoint. **Off unless explicitly enabled**; the local `.env` enables it. |
| `NEXUS_AUTH_COOKIE_SECURE` | no | `true` | `Secure` flag (and `__Host-`/`__Secure-` cookie prefixes). **Must be `true` in staging/production** (validated at startup). |
| `NEXUS_AUTH_ALLOWED_ORIGINS` | no | empty | Comma-separated `scheme://host[:port]` allowlist checked against `Origin` on refresh/logout. Must be `https` when deployed. |
| `NEXUS_CSRF_SECRET` | **yes** | — | HMAC key for CSRF tokens, at least 32 bytes. All **new** tokens are signed with it. Secret. |
| `NEXUS_CSRF_PREVIOUS_SECRETS` | no | empty | Comma-separated, validate-only secrets for a rotation window (max 5, each ≥ 32 bytes, never equal to the current one). Secret. |
| `NEXUS_JWT_KEY_ID` | **yes** | — | `kid` of the active signing key (`[A-Za-z0-9._-]{1,64}`). |
| `NEXUS_JWT_SIGNING_KEY` | **yes** | — | Active Ed25519 private key, base64-encoded PKCS#8 PEM. Secret, **never committed**. |
| `NEXUS_JWT_PREVIOUS_PUBLIC_KEYS` | no | empty | JSON object `{"kid": "<base64 PEM public key>"}` still accepted for verification during rotation. Must not contain the active `kid`. |
| `NEXUS_JWT_ISSUER` / `NEXUS_JWT_AUDIENCE` | no | `nexus` / `nexus-api` | `iss` / `aud` claims, set and verified. |
| `NEXUS_ACCESS_TOKEN_TTL_SECONDS` | no | `900` | Access-token lifetime (60–3600). |
| `NEXUS_REFRESH_TOKEN_TTL_SECONDS` | no | `604800` | Refresh-token idle lifetime. Must exceed the access TTL. |
| `NEXUS_SESSION_MAX_AGE_SECONDS` | no | `2592000` | Absolute session lifetime. Must be ≥ the refresh TTL. |
| `NEXUS_INVITATION_TTL_SECONDS` | no | `604800` | Invitation token lifetime. |

| `NEXUS_RATE_LIMIT_LOGIN_IP_PER_MINUTE` | no | `30` | Login attempts per client IP per minute (one source can't spray many accounts). |
| `NEXUS_RATE_LIMIT_LOGIN_PAIR_FREE_FAILURES` | no | `5` | Failures per (email, IP) before progressive delays (2^n s). |
| `NEXUS_RATE_LIMIT_LOGIN_PAIR_WINDOW_SECONDS` | no | `900` | How long (email, IP) failures are remembered. |
| `NEXUS_RATE_LIMIT_LOGIN_EMAIL_FAILURES_PER_HOUR` | no | `50` | Failures per email across all IPs before a short soft throttle. |
| `NEXUS_RATE_LIMIT_LOGIN_EMAIL_MAX_DELAY_SECONDS` | no | `60` | Cap for the per-email soft throttle (a throttle, never a lockout). |
| `NEXUS_RATE_LIMIT_MAX_DELAY_SECONDS` | no | `300` | Cap for (email, IP) progressive delays. |
| `NEXUS_RATE_LIMIT_SIGNUP_PER_HOUR` | no | `5` | Signups per client IP per hour. |
| `NEXUS_RATE_LIMIT_INVITATION_ACCEPT_PER_WINDOW` | no | `10` | Invitation acceptance attempts per client IP per window. |
| `NEXUS_RATE_LIMIT_INVITATION_ACCEPT_WINDOW_SECONDS` | no | `900` | Window for the invitation-accept limit. |
| `NEXUS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS` | no | `30` | `Retry-After` when Redis is down (auth endpoints return 503: fail closed). |

Validation errors name the offending variable but **never echo secret values**.

#### Cookies: local vs deployed
| | Local development | Staging / production |
|---|---|---|
| `NEXUS_AUTH_COOKIE_SECURE` | `true` (default). Chrome, Edge and Firefox accept Secure cookies on `http://localhost`. Use `false` only for plain-HTTP tools that don't (e.g. Safari, raw HTTP clients). | **`true`, enforced** |
| Cookie names | `__Secure-nexus_refresh`, `__Host-nexus_csrf` when Secure; the unprefixed `nexus_refresh` / `nexus_csrf` when not | `__Secure-nexus_refresh`, `__Host-nexus_csrf` |
| Refresh cookie | `HttpOnly; SameSite=Strict; Path=/v1/auth`, never readable by JavaScript | same, plus `Secure` |
| Allowed origins | `http://localhost:*` acceptable | `https://` only, enforced |

#### JWT signing key: generation, rotation, recovery
- **Generate** (local): `uv run --project backend python scripts/generate_env.py` writes
  `NEXUS_JWT_KEY_ID` and `NEXUS_JWT_SIGNING_KEY`. For deployments, generate a key with the same
  tooling (`nexus keys generate-jwt` in M1 step 8) and store it only in the secret store.
- **Rotate (no downtime):**
  1. Generate key B.
  2. Deploy with key B active (`NEXUS_JWT_KEY_ID`, `NEXUS_JWT_SIGNING_KEY`) and key A's
     **public** key in `NEXUS_JWT_PREVIOUS_PUBLIC_KEYS`.
  3. Wait at least the access-token lifetime plus 60 seconds.
  4. Remove key A.

  Refresh tokens are opaque and unaffected.
- **Compromise or loss:**
  1. Deploy a new key **without** the old key in the previous-keys list. All access tokens
     become invalid immediately, and clients refresh using their refresh cookie.
  2. If refresh tokens may also be exposed, revoke all sessions (`nexus sessions revoke-all`,
     M1 step 8, audited).

#### CSRF secret rotation (U4)
1. Move the current secret into `NEXUS_CSRF_PREVIOUS_SECRETS`.
2. Deploy a new `NEXUS_CSRF_SECRET`. New tokens are always signed with it; a token validated by a
   previous secret is re-issued with the new one on that refresh.
3. After at least the refresh-token idle lifetime (or sooner, accepting that some users must log
   in again), remove the old secret from `NEXUS_CSRF_PREVIOUS_SECRETS`.

Secrets and CSRF tokens are never logged.

## Migration job settings (`MigrationSettings`): `nexus migrate`

| Variable | Required | Default | Description |
|---|---|---|---|
| `NEXUS_DATABASE_MIGRATION_URL` | **yes** | — | DB URL as the schema-owning **`nexus_owner`** role, `postgresql+asyncpg://`. Secret. Only the migrate job receives it. |
| `NEXUS_LOG_LEVEL` | no | `INFO` | As above. |
| `NEXUS_LOG_FORMAT` | no | `json` | As above. |

CLI option: `nexus migrate --revision <rev> --config <path to alembic.ini>` (defaults `head`,
`alembic.ini`).

## Docker Compose inputs (`.env` at repository root)

Used only for compose interpolation and by the infrastructure containers. They are **not** read by
the application directly.

| Variable | Required | Default | Description |
|---|---|---|---|
| `POSTGRES_SUPERUSER_PASSWORD` | **yes** | — | `postgres` superuser (bootstrap only; never used by the app). |
| `NEXUS_DB_OWNER_PASSWORD` | **yes** | — | Password for `nexus_owner` (set by `deploy/postgres/bootstrap.sql`). |
| `NEXUS_DB_APP_PASSWORD` | **yes** | — | Password for `nexus_app`. |
| `S3_LEDGER_ACCESS_KEY` / `S3_LEDGER_SECRET_KEY` | **yes** | — | Milestone 4.1 closure: the deletion ledger's SeaweedFS identity (its own bucket only). `scripts/generate_env.py --add-missing` adds them. |
| `NEXUS_RETENTION_LEDGER_BUCKET` | no | `nexus-retention-ledger` | The ledger bucket created by `seaweedfs-init` (local Compose only). |
| `NEXUS_RETENTION_LEDGER_ENDPOINT_URL`, `NEXUS_RETENTION_LEDGER_BUCKET`, `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID`, `NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY` | **yes** (`docker-compose.prod.yml`) | — | Final follow-up: the independent ledger store's endpoint (https), bucket and credentials, from the provider. The production SeaweedFS no longer hosts the ledger, and `S3_LEDGER_*` are not used there. |
| `NEXUS_DB_PURGE_PASSWORD` | **yes** for the retention-worker | — | Milestone 4.1. Password for `nexus_purge`, at least 16 characters (bootstrap `nexus.purge_password`). Existing databases: re-run the bootstrap script with it before migrating to 0028. `scripts/generate_env.py --add-missing` adds it to an existing `.env`. |
| `REDIS_PASSWORD` | **yes** | — | Redis `requirepass`. |
| `RABBITMQ_PASSWORD` | **yes** | — | RabbitMQ user `nexus`. |
| `S3_ADMIN_ACCESS_KEY` / `S3_ADMIN_SECRET_KEY` | **yes** | — | SeaweedFS admin identity (bucket-init job only). |
| `S3_APP_ACCESS_KEY` / `S3_APP_SECRET_KEY` | **yes** | — | SeaweedFS app identity, scoped to `NEXUS_S3_BUCKET` (Read/Write/List/Tagging). |
| `QDRANT_API_KEY` | **yes** | — | Qdrant admin key (`QDRANT__SERVICE__API_KEY`). Passed to the qdrant and **worker** containers only. Must differ from the read-only key. |
| `QDRANT_READ_ONLY_API_KEY` | **yes** | — | Qdrant read-only key (`QDRANT__SERVICE__READ_ONLY_API_KEY`). Passed to the qdrant and **api** containers only. |
| `NEXUS_S3_BUCKET` | no | `nexus-local` | Bucket created by `seaweedfs-init` and used by the app. |
| `NEXUS_CONTAINER_ENV` | no | `local` | `NEXUS_ENV` inside containers. |
| `NEXUS_CONTAINER_LOG_LEVEL` | no | `INFO` | `NEXUS_LOG_LEVEL` inside containers (containers always log JSON). |
| `NEXUS_CONTAINER_SIGNUP_ENABLED` | no | `false` | `NEXUS_SIGNUP_ENABLED` inside containers (local `.env` sets `true`). |
| `NEXUS_CONTAINER_AUTH_COOKIE_SECURE` | no | `true` | `NEXUS_AUTH_COOKIE_SECURE` inside containers. |
| `NEXUS_CONTAINER_AUTH_ALLOWED_ORIGINS` | no | empty | `NEXUS_AUTH_ALLOWED_ORIGINS` inside containers. |

`NEXUS_CSRF_SECRET`, `NEXUS_CSRF_PREVIOUS_SECRETS`, `NEXUS_JWT_KEY_ID`, `NEXUS_JWT_SIGNING_KEY` and
`NEXUS_JWT_PREVIOUS_PUBLIC_KEYS` are passed to the containers unchanged from `.env`.
| `NEXUS_IMAGE_TAG` | no | `dev` | Tag for the built `nexus-backend` image. |
| `NEXUS_WORKER_CONCURRENCY` | no | `4` | Celery prefork processes in the `worker` container. |
| `NEXUS_HOST_API_PORT` | no | `8080` | Host port → api:8000. |
| `NEXUS_HOST_POSTGRES_PORT` | no | `5432` | Host port → postgres:5432. |
| `NEXUS_HOST_REDIS_PORT` | no | `6379` | Host port → redis:6379. |
| `NEXUS_HOST_AMQP_PORT` | no | `5672` | Host port → rabbitmq:5672. |
| `NEXUS_HOST_RABBITMQ_UI_PORT` | no | `15672` | Host port → RabbitMQ management UI. |
| `NEXUS_HOST_S3_PORT` | no | `8333` | Host port → SeaweedFS S3 gateway (also used for presigned URLs). |

**Password constraints:** values are embedded in connection URLs, `PGOPTIONS` and JSON. Use
URL-safe characters only (letters, digits, `-`, `_`), with no spaces or backslashes. The generator
script complies.

## Production Compose and the web server

The production stack (`deploy/compose/docker-compose.prod.yml`) reads the secrets above from
`.env` and its own non-secret settings from `deploy/compose/prod.env`
(`NEXUS_PUBLIC_HOST`, `NEXUS_PUBLIC_ORIGIN`, `NEXUS_WEB_TLS_MODE`, `NEXUS_WEB_BIND_ADDRESS`,
`NEXUS_TLS_DIR`, `NEXUS_IMAGE_TAG` and optional ones). The `web` container has its own
`NEXUS_WEB_*` variables. Both tables are in
[deployment.md](deployment.md#environment-variables).

- The production file fixes `NEXUS_ENV=production` and `NEXUS_AUTH_COOKIE_SECURE=true`.
- `FORWARDED_ALLOW_IPS` (read by uvicorn, not by `Settings`) is set on the api to the `web`
  container's address, so the API believes `X-Forwarded-For` and `X-Forwarded-Proto` from
  that proxy only. Without it, every user shares one address for rate limits and the audit
  log.
- `SSL_CERT_FILE` on the api and workers points at the internal CA that signed Qdrant's
  certificate. It replaces the default trust store of those processes.

## Test-only variables

| Variable | Description |
|---|---|
| `NEXUS_TEST_FASTEMBED_CACHE` | Path of an existing, verified model cache. When set, `tests/unit/test_embeddings_real_model.py` loads the real model from it (offline, sockets blocked); otherwise that test is skipped. |
| `NEXUS_E2E_BASE_URL`, `NEXUS_E2E_TLS_INSECURE`, `NEXUS_E2E_DEV_HOOKS`, `NEXUS_E2E_REAL_MODEL` | Browser-test targets: see [frontend.md](frontend.md#environment-variables). |
| `TESTCONTAINERS_RYUK_DISABLED` | Set to `true` by the integration conftest (the reaper is unreliable on some Docker Desktop setups; fixtures stop containers explicitly). |
