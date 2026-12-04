# Operations guide

Process roles, database and migration workflow, operator commands, key management, backups and
deployment requirements. Configuration variables are in [configuration.md](configuration.md);
local setup is in the [README](../README.md). Running the production stack (web server, TLS,
health checks, logs, backup scope, troubleshooting) is in [deployment.md](deployment.md).

> **Status.** M1 is verified locally: the full test suite, a Docker Compose stack with health
> checks, and catalog-level privilege checks. It has **not** been deployed to a production
> environment, load-tested, or run against managed infrastructure (managed PostgreSQL,
> RabbitMQ, Redis or S3, TLS termination, secret stores). Treat the requirements below as
> preconditions for a deployment, not as completed work.

## Process roles
One backend image, one entrypoint (`nexus`):

| Command | Role | Database role | Notes |
|---|---|---|---|
| `nexus migrate` | one-off job before each deploy | `nexus_owner` (`NEXUS_DATABASE_MIGRATION_URL`) | Never run by the API. Advances the schema to `head`. |
| `nexus api` | HTTP API (uvicorn) | `nexus_app` | Health checks: `GET /healthz` (liveness) and `GET /readyz` (database, Redis, broker, and Qdrant when `NEXUS_QDRANT_URL` is set). Graceful shutdown within `NEXUS_API_SHUTDOWN_GRACE_SECONDS`. |
| `nexus worker` | Celery worker(s) | `nexus_app` | Warm shutdown on SIGTERM. Unfinished messages are redelivered (`acks_late`). |
| `nexus beat` | Celery scheduler | none | Run **exactly one** instance. Milestone 4.1: publishes the retention sweep every `NEXUS_RETENTION_SWEEP_INTERVAL_SECONDS`. |
| `nexus worker --queues=agents --pool=threads --concurrency=1` | agent-worker (Phase 5) | `nexus_app` | The only consumer of `agents` (agent runs, evaluations and their batches). Loads the embedding model; needs the models file (and `NEXUS_MCP_SERVERS_FILE` for tools). Scale with replicas, never with `--concurrency`. |
| `nexus worker --queues=agents_priority --pool=threads --concurrency=1` | agent-resume-worker (Milestone 2.1) | `nexus_app` | The only consumer of `agents_priority` (approval resumes): capacity reserved for runs continuing after a human decision. Same image, settings, models file and MCP servers file as the agent-worker. Scale with replicas. |
| `nexus worker --queues=retention --pool=solo --concurrency=1` | retention-worker (Milestone 4.1) | `nexus_purge` (`NEXUS_PURGE_DATABASE_URL`) | The only consumer of `retention` (hourly sweep, one purge per due document) and the only process with purge credentials. Needs object storage and the admin Qdrant key. See "Retention and purging". |
| `nexus retention …` | operator CLI (Milestone 4.1) | `nexus_purge`; `hold …` uses `nexus_owner` (migration credentials) | Status, sweep, ledger export/replay, user erasure; legal holds. |
| `nexus users …` / `bootstrap-tenant` / `sessions …` / `keys …` | operator CLI | `nexus_app` (same guarded gateway as the API) | Run only where the deployment's credentials already are. |

Compose `stop_grace_period`: api 30 s, worker 60 s. Verified locally: all three app processes exit
with code 0 on `docker compose stop`.

## Database setup and migrations
1. **Bootstrap** (superuser, once per database, re-runnable): `deploy/postgres/bootstrap.sql`.
   - It creates `nexus_owner` (schema owner) and `nexus_app` (runtime role: no superuser, no RLS
     bypass, no role inheritance), and the `vector` and `citext` extensions.
   - Passwords are passed as session settings (`nexus.owner_password`, `nexus.app_password`),
     never inline.
   - Later milestones added roles to the same script: `nexus_recon` and `nexus_ledger`
     (migration 0011), `nexus_retention` and `nexus_purge` (0028), and the login-less
     `nexus_dispatch` (0029). **Run the current `bootstrap.sql` before migrating**: on a fresh
     database, and again on an existing one before each of those migrations. It is idempotent.
   - Compose runs it on first start only (`deploy/postgres/initdb`). To re-run it on an existing
     Compose database: `docker compose … exec postgres
     /docker-entrypoint-initdb.d/10-nexus-bootstrap.sh`.
2. **Migrate:** `nexus migrate` (Compose: the `migrate` service; host: `uv run nexus migrate`).
   - Migrations `0001`–`0010` are forward-only in practice. Downgrades exist and are tested, but
     some remove protections (for example `0010` → `0009` removes the invitation-token proof).
     Never downgrade a live database without a reviewed plan.
   - **Compose caches the image.** After pulling new migrations, use
     `docker compose … run --rm --build migrate`.
3. **Verified paths:** a clean database to head, and an M0 database (bootstrapped with the M0
   `bootstrap.sql`, at revision `0001`) upgraded to head. Both end with identical runtime grants,
   and the catalog-wide checks pass (`tests/integration/test_m1_closeout.py`).

## Operator commands
Passwords are **prompted** (hidden, asked twice, terminal required) and are **never** arguments.
Every state-changing command writes an audit row (`actor_type = operator`, actor id derived from
the OS login) in the same transaction as the change. If auditing fails, nothing changes. Refusals
exit non-zero with a safe message.

| Command | What it does |
|---|---|
| `nexus bootstrap-tenant --slug S --name N --owner-email E [--owner-name F]` | Creates an organization and its **founding owner** in one transaction. A new account is prompted for a password; an existing account is attached without touching its password. A rerun with the same slug and owner is a no-op; a slug owned by anyone else is refused. Prints the tenant id. |
| `nexus users reset-password --email E --tenant <slug-or-id>` | Sets a new password and revokes **all** of the user's sessions in every tenant. Audited in the named tenant (the user must be an active member there). |
| `nexus sessions revoke-all --tenant <id> --email E` | Revokes one member's sessions in that tenant. |
| `nexus sessions revoke-all --tenant <id> --yes` | Revokes **every** session in that tenant (`--yes` is required). Final; reruns revoke only what is still active. |
| `nexus keys generate-jwt [--kid K]` | Prints a new Ed25519 key pair to **stdout**: `NEXUS_JWT_KEY_ID`, `NEXUS_JWT_SIGNING_KEY` and the public key. Nothing is logged. Pipe it straight into your secret store; never commit it. |

**Fleet-wide revocation is tenant by tenant.** There is no cross-tenant enumeration or
platform-admin tooling in M1 (U5). After a refresh-token exposure, run `sessions revoke-all
--tenant <id> --yes` for each affected tenant id from your deployment inventory.

## JWT signing keys
- **Storage:** the private key lives only in the environment or a secret store
  (`NEXUS_JWT_SIGNING_KEY`, base64 PKCS#8 PEM). `.env` is git-ignored, and gitleaks runs in
  pre-commit and CI. The API publishes public keys only at `/.well-known/jwks.json`.
- **Rotation (no downtime):**
  1. `nexus keys generate-jwt` creates key B.
  2. Deploy with B active and A's public key in `NEXUS_JWT_PREVIOUS_PUBLIC_KEYS`
     (`{"<kid-A>": "<base64 public PEM>"}`). Tokens signed by A stay valid; new tokens use B.
  3. After at least the access-token lifetime plus 60 s, remove A.
- **Compromise:** deploy a new key **without** the old one in the previous list. Every access
  token becomes invalid, and clients refresh transparently (refresh tokens are opaque and
  unaffected). If refresh tokens may also be exposed, revoke sessions per tenant (above).
- **CSRF secret rotation:** add the old value to `NEXUS_CSRF_PREVIOUS_SECRETS`, deploy the new
  `NEXUS_CSRF_SECRET`, wait at least the refresh idle lifetime, then remove the old value.

## Retention and purging (Milestone 4.1)
- **Policy:**
  - deleted documents are permanently purged 7 days after deletion (file, extracted text,
    vectors, derived rows);
  - conversations: 90 days after their last activity; a conversation its user deleted: 7 days
    after the deletion;
  - finished agent runs, with their events and approvals: 90 days;
  - evaluation answer text: redacted after 30 days;
  - audit rows: 365 days;
  - backups: 30 days;
  - new API keys expire after 90 days;
  - owners may change the workspace values within the platform limits (Settings → Data
    retention). Details: [reports/milestone-4-1](reports/milestone-4-1/README.md).
- **Upgrading to 0028:** re-run `bootstrap.sql` with `nexus.purge_password` (initdb script:
  `NEXUS_DB_PURGE_PASSWORD`), then migrate. 0028 refuses to run without the two new roles.
  Documents already deleted get a full 7-day grace period from the first sweep.
- **Upgrading to 0029 (Milestone 5):**
  1. Re-run `bootstrap.sql` as the superuser (command above). It creates `nexus_dispatch`
     (NOLOGIN, no password, no elevated attribute), lets only `nexus_owner` `SET ROLE` to it, and
     grants it USAGE on the schema. No new password or `.env` value is needed.
  2. Run `nexus migrate`.
  - A fresh installation needs nothing extra: the first start runs the current script.
  - 0029 refuses to run, and changes nothing, when the role is missing, can log in, has an
    elevated attribute, is a member of another role, has any member other than the migration
    role, or may create objects in the schema. The message names `bootstrap.sql`.
  - Details and the checks made: [reports/milestone-5](reports/milestone-5/README.md) §11.4.
- **Commands** (purge credentials):
  - `nexus retention status`: counts per workspace, no changes;
  - `nexus retention sweep [--tenant ID]`;
  - `nexus retention flush-ledger` (write queued deletion events to the ledger bucket now);
  - `nexus retention replay [--since ISO]`: after a restore, before traffic;
  - `nexus retention erase-user --user-id ID --yes`: pseudonymise a user removed from every
    workspace.
- **Legal holds** (migration credentials, never the purge role):
  - `nexus retention hold place --tenant ID --scope tenant|document|user [--document ID]
    [--user ID] --reason "..."`;
  - `hold release --id ID --reason "..."`;
  - `hold list [--tenant ID] [--all]`;
  - a hold stops every automatic purge in its scope until released; workspace owners can't see
    or lift it.
- **Failures:**
  - a purge that can't reach object storage or Qdrant records `last_error` and retries with
    backoff (2^n minutes, at most 6 h); it is never recorded as complete. `status` shows
    `documents_failing`;
  - a lost or failed task is published again by the next sweep;
  - a killed worker's transaction rolls back, and the next attempt repeats the idempotent steps;
  - a purge ends any unfinished agent run that still holds copies of the document's passages
    (`failed`, `source_purged`), clearing its checkpoint and tool results.
- **Deletion ledger:** a dedicated bucket and identity (`NEXUS_RETENTION_LEDGER_*`), in
  production on a separate storage service (an independent failure domain; checked at startup).
  Every purge first writes its intent there and reads it back; with the ledger unavailable,
  purges fail with `ledger_unavailable` and delete nothing (alert on it). Other deletion events
  are queued with each deletion (same transaction) and written within a minute; see
  [deploy/backup/README.md](../deploy/backup/README.md).

## Backup and recovery
- **Milestone 4.1:** `deploy/backup/nexus_backup.py` (create, verify, 30-day prune) and the
  restore runbook with the deletion-ledger replay: [deploy/backup/README.md](../deploy/backup/README.md).
  Restore as the superuser **keeping ownership** (no `--no-owner`), then `nexus retention replay`
  before the API serves traffic.
- **Back up as a privileged role.** Every table has **forced** row-level security, so `pg_dump`
  run as `nexus_owner` or `nexus_app` **fails** (verified: "query would be affected by
  row-level security policy"). Use the PostgreSQL superuser, or a dedicated backup role with
  `BYPASSRLS`, managed by infrastructure **outside** the application. Never grant `BYPASSRLS`
  to `nexus_app` or `nexus_owner`.
- **Restore** into a database bootstrapped with `bootstrap.sql`, then run `nexus migrate` to
  reach `head`. Roles are cluster-level and not included in a database dump.
- **The audit log is append-only for every application role.** Since Milestone 4.1 the only
  deletions are the approved retention purges, by the purge functions of migration 0028 (see
  "Retention and purging"); no application role can delete anything itself.
- **Restore drill (2026-11-28, workstation):** a superuser `pg_dump` of the E2E database
  (43 MB, revision 0022) restored with `psql -v ON_ERROR_STOP=1` into an empty database in
  8 s with no errors; revision and row counts (tenants, documents, conversations, audit log)
  matched the source. The source database was then migrated 0022 -> 0026 and the browser
  suite passed on it.
- **Redis** holds only rate-limit counters, task idempotency markers and task results; it can be
  lost (rate limits reset). **RabbitMQ** queues are durable; back up broker definitions.
  **Object storage** follows the provider's backup model.
- Recovery after losing JWT keys or the CSRF secret: generate new ones (all users sign in again).
- **Document vectors (G2.2–G2.6).**
  - **What lives where:** chunk text and the ingestion records are in PostgreSQL; the vectors are
    in Qdrant (`qdrant_storage`).
  - **Back up Qdrant together with PostgreSQL** (snapshots, below). If Qdrant data is lost
    anyway, vectors can be **rebuilt from PostgreSQL** (G2.9, ADR-0032). This is the recovery
    procedure below.
- **Recovering lost or partial vectors** (per workspace).
  - **Prerequisites:**
    - the ingest-worker is running with the same embedding model that indexed the documents;
    - Qdrant is reachable;
    - for Ollama answers, nothing else is needed.
  - **Steps:**
    1. Check the damage: `GET /v1/documents/{id}/index-status` returns `complete`, `partial`,
       `missing`, `excess`, `not_indexed` or `unavailable`, with counts only.
    2. As an owner or admin of the workspace, using a user session (API keys are refused):
       `POST /v1/documents/reindex` with `{"only_incomplete": true}`. Repeat with
       `{"after": <next_after>}` until `next_after` is `null`. Each ready document whose index
       is incomplete gets one re-index task.
    3. Watch the ingest-worker logs: `document_reindex_finished` (status, chunks, points before
       and after) or `document_reindex_failed` (`error_code`). Re-check index status.
  - **Single document:** `POST /v1/documents/{id}/reindex` (`documents:write`, keys allowed).
  - **Safe to repeat:**
    - points are upserted by chunk id, so there are no duplicates;
    - nothing is deleted, except vectors of a document deleted during its re-index;
    - the ingestion state is never changed;
    - pending, failed, cancelled and deleted documents are never indexed.
  - **Error codes:**
    - `embedding_model_mismatch`: the worker has a different model; re-ingest instead.
    - `chunk_integrity_failed`: stored chunks are corrupt; restore PostgreSQL from backup.
    - `index_metadata_missing`.
    - Outages (`vector_store_unavailable`) are retried three times; a final failure can simply
      be requested again.
  - **Every workspace at once:** there is no deployment-wide command. That would need a
    reviewed system purpose (ADR-0015), so each workspace's owner or admin runs step 2.
- **Document trust (G2.10, ADR-0033)** lives in PostgreSQL (`document_trust`) and is backed up with it.
  - Re-indexing never changes it.
  - After restoring a backup taken before migration 0015, documents show `trust: null` (`unscreened`). Re-indexing screens them: `POST /v1/documents/reindex` with `{"only_incomplete": false}` per workspace.
- **The Ollama model** (`ollama_models` volume, G2.7) needs no backup either. Re-run
  `-f deploy/compose/ollama.override.yml --profile llm-models run --rm ollama-model-pull`, which
  re-downloads the model and checks the pinned digest. Ollama itself has no outbound network
  (internal `llm_net`), so it cannot fetch models on its own.
- **The embedding model cache** (`embedding_models` volume) needs no backup: it holds only public,
  pinned files. Run `--profile models run --rm embedding-model-pull` again to recreate and verify
  it. Until then the ingest-worker refuses to start, and queued ingestions wait.

## Qdrant vector store (P0a, ADR-0022)

```
 host (127.0.0.1 only): api 8080 and the existing infra ports. Qdrant: none.
 ┌───────────────────── default network (egress) ──────────────────────┐
 │ postgres  redis  rabbitmq  seaweedfs  migrate  beat   api   worker  │
 └──────────────────────────────────────────────────────┬──────┬───────┘
 ┌───────────── qdrant_net (internal: no egress, no ports) ──────┴──────┴───────┐
 │ qdrant (uid 1000, read-only rootfs)          api: read-only key  worker: admin │
 └──────────────────────────────────────────────────────────────────────────────┘
```

- **Image:** `qdrant/qdrant:v1.20.2-unprivileged@sha256:f6076510…5277` (Docker Hub
  multi-arch index). Change it only together with CI's pre-pull list (test C5 enforces this) and
  after verifying the new digest against the registry.
- **Verify a running stack:**
  `bash scripts/verify_qdrant_deployment.sh` (`ENV_FILE=…` and `PROJECT=…` for non-default
  locations). It checks authenticated readiness in the api and the worker, that the api's key
  is refused a write and the worker's key can create and delete, that the admin key is absent
  from the api's environment, that Qdrant has no egress and no host port, and the hardening of
  the running container. Keys are never printed. CI runs it after `up --wait`.
- **Startup vs readiness:** the Compose healthcheck only proves port 6333 is listening.
  Readiness is the authenticated check in `/readyz` (api) and `nexus.system.dependency_check`
  (worker).
- **Key rotation:** generate a new value, update `QDRANT_API_KEY` or `QDRANT_READ_ONLY_API_KEY`
  in the secret store/`.env`, then recreate `qdrant` together with the service that holds that
  key (`api` for the read-only key, `worker` for the admin key) and run the verification script.
  Qdrant reads keys at startup, so there is a short readiness gap; there is no dual-key window
  for the read-only key.
- **Backups:** collection snapshots (worker/admin key) are written to the `qdrant_snapshots`
  volume; alternatively back up the `qdrant_storage` volume while Qdrant is stopped. Snapshots
  restore only to the same or the next minor Qdrant version. A read-only key can download
  snapshots (that is read access) but cannot create, delete or recover them.
- **Host-run development:** Qdrant is unreachable from the host by design; run the `app` profile
  when you need it. Leave `NEXUS_QDRANT_URL` unset for host-run processes.
- **Deployed environments:** `NEXUS_QDRANT_URL` must be `https://` (startup refuses `http://` in
  staging/production). Internal network isolation is **not** a substitute for TLS outside a
  single local host.

## Document screening and review (G2.10, ADR-0033)

- **Monitoring.**
  - The ingest-worker logs `document_screening_flagged` (counts only) for each flagged document.
  - `document_ingest_finished` and `document_reindex_finished` carry `trust_level`.
  - Reviews log `document_trust_changed` and are audited as `document.trust_changed`.
- **Review queue.** `GET /v1/documents?trust=flagged` (and `?trust=unscreened` after an upgrade).
- **Decisions** (owners and admins, user session):
  - `POST /v1/documents/{id}/trust` with `{"decision": "quarantine"}` excludes the document from retrieval immediately. Its vectors are kept, so it is reversible.
  - `{"decision": "approve"}` accepts it, or releases it from quarantine.
  - Approval never turns off query-time screening.
- **Upgrading to 0015.** Existing documents are `unscreened` and stay retrievable. Re-index each workspace (`POST /v1/documents/reindex`, `{"only_incomplete": false}`) to screen them; this re-embeds every document, so plan for the embedding time.
- **Cost.** Screening takes about 0.4 ms per chunk (about 2% of embedding time) and runs off the event loop; a 10 MiB document takes about 4 s.

## Local models: default and quality route (G2.12, ADR-0034)

| | Default: `llama3.2:3b` | Opt-in quality: `qwen3:14b` |
|---|---|---|
| Compose files | `ollama.override.yml` | plus `ollama-quality.override.yml` |
| Ollama `mem_limit` | 6g (unchanged) | 16g |
| Memory (cgroup v1 kernel peak, G2.13) | **4.86 GiB** of the 6 GiB limit: anonymous 4.73 GiB, page cache 0, working set 4.74 GiB; `failcnt` 0, no OOM (37 questions plus concurrency 2) | **11.67 GiB** of 16 GiB: anonymous 11.52 GiB, page cache 0; `failcnt` 0, no OOM |
| Answer latency, median / p95 (CPU) | about 4 s / 6–7 s | about 13–15 s / 20–25 s |
| Disk | 2.0 GB | 9.3 GB |
| Pull job | `--profile llm-models` | `--profile llm-models-quality` |
| Who can use it | every caller (`gateway:use`, or RAG `chat:use`) | requests naming the alias, in workspaces with `quality_models_enabled: true` |

- **One Ollama server serves both models, one at a time.** Mixed traffic pays a 2–7 s reload when
  the model switches.
- **Never raise the default 6g just for Qwen:** use the quality profile on a host with about 16 GB
  to spare. It is not feasible on 8 GB hosts.
- **Network.**
  - The serving `ollama` container runs with `OLLAMA_NO_CLOUD=1` on the internal `llm_net`: no
    egress, and no cloud attempts at startup.
  - Only the one-off pull jobs need outbound access, to `registry.ollama.ai`, on the default
    network.
  - The pull jobs keep Ollama's default cloud setting (not verified with `OLLAMA_NO_CLOUD`, since
    that would need a download).
- **GPU.** CUDA does not initialise in the pinned image under Docker Desktop/WSL on the
  workstation (G2.11), so both models run on the CPU.

## Model deadlines, quality limits and memory (G2.13, ADR-0035)

**Per-route deadlines.**
- Set `timeout_seconds` (1–600) on a route in the models file. Without it the route uses
  `NEXUS_LLM_REQUEST_TIMEOUT_SECONDS` (default 60, at most 60).
- Example: `local` (Llama) keeps 60 s; `quality` (Qwen) uses 120 s. G2.13 measured Qwen's p95 at
  44 s at concurrency 2 on CPU.
- A timeout answers **504 `provider_timeout`** and is never retried. The HTTP call is cancelled,
  and Ollama then cancels the generation (verified: `srv stop: cancel task` in its log, CPU idle
  within 1 s). A gateway backstop cancels any provider call that runs more than 1 s past its
  deadline.

**Quality-route limits,** per workspace, in Redis, fail closed:

| Setting | Default | Over the limit |
|---|---|---|
| `NEXUS_LLM_QUALITY_MAX_CONCURRENT_PER_WORKSPACE` | 1 | 429 `quality_concurrency_limited`, `Retry-After: 2` |
| `NEXUS_LLM_QUALITY_REQUESTS_PER_DAY_PER_WORKSPACE` | 200 (`0` = no quota) | 429 `quality_quota_exceeded`, `Retry-After` = seconds to UTC midnight |
| Redis unreachable | - | 503 `quality_limiter_unavailable` (quality routes only) |

- **Not limited:** standard routes (Llama) are never limited or counted. Requests refused for
  opt-in, concurrency or authorization consume no quota.
- **Topology.** The guarantee holds for any number of API processes or replicas **sharing one
  Redis**, as in Compose. It is not guaranteed across separate Redis instances or Redis Cluster.
  If Redis restarts without persistence, in-flight leases and today's counters are lost: limits
  are briefly lenient, and authorization is unaffected.
- **Troubleshooting:**
  - *Unexpected 429 `quality_concurrency_limited`:* inspect the workspace's leases with
    `ZRANGE nexus:llmq:leases:<tenant_id> 0 -1 WITHSCORES`, run in the API's Redis database. Each
    lease expires by itself at its score (epoch ms): the deadline + 30 s.
  - *Quota:* `GET nexus:llmq:quota:<tenant_id>:<YYYY-MM-DD>` (UTC date). Deleting the key resets
    that workspace's day.
  - *503 `quality_limiter_unavailable`:* the API can't reach Redis. Authentication is also failing
    closed in that case.
  - *Logs:* `llm_quality_concurrency_limited`, `llm_quality_quota_exceeded`,
    `llm_quality_limiter_unavailable`, `llm_quality_permit_release_failed` (alias and exception
    type only).

**Memory (cgroup v1 counters inside the Ollama container, G2.13).**
- **Measurements** (fresh containers, workstation CPU, `num_ctx` 8192):
  - Llama under 6 GiB: kernel peak (`memory.max_usage_in_bytes`) **4.86 GiB**; anonymous `rss`
    4.73 GiB; page cache 0; working set (usage minus inactive file) 4.74 GiB; `failcnt` 0;
    `oom_kill` 0; no restarts.
  - Qwen under 16 GiB: peak **11.67 GiB**; anonymous 11.52 GiB; page cache 0; `failcnt` 0; no
    OOM.
- **Correction to G2.12.** Ollama holds the model in **anonymous memory**, not reclaimable page
  cache, so the peak is the real working set. The higher `docker stats` figures seen in G2.11 and
  G2.12 (5.7 and 14.1 GiB) are not the cgroup's own counters.
- **Limits stay unchanged.** Llama has about 1.1 GiB (19%) of headroom under 6g, and Qwen about
  4.3 GiB under 16g. The evidence supports keeping both limits. Llama's margin shrinks if
  `NEXUS_LLM_OLLAMA_NUM_CTX` is raised: the KV cache grows with it.
- **How to measure:** `docker exec <ollama> cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes`,
  plus `memory.stat` (`total_rss`, `total_cache`, `total_inactive_file`) and `memory.oom_control`.
  On cgroup v2 hosts the equivalents are `memory.peak`, `memory.stat` (`anon`, `file`) and
  `memory.events`.

## Agents, tools, approvals and evaluations (Phases 5-8)
- **Where they run:** new runs and evaluations on the agent-worker (queue `agents`); approval
  resumes on the agent-resume-worker (queue `agents_priority`, Milestone 2.1). Watch
  `nexus_queue_messages_ready{queue="agents"}`: a long queue means runs and evaluations wait; add
  agent-worker replicas. `agents_priority` should stay near 0: a backlog there means resumes
  arrive faster than the resume pool runs them (add agent-resume-worker replicas) or that no
  agent-resume-worker is running (check `docker compose ps` and the queue's consumer count). Each
  replica of either loads the embedding model (limit 768 MiB; measured in
  docs/reports/milestone-2.1).
- **A worker crash** (OOM kill, host restart): the run or evaluation continues on the next
  agent-worker (a resume: on the next agent-resume-worker, after a restart if it is the only
  replica) within about one lock lease (`NEXUS_TASK_LOCK_LEASE_SECONDS`, default 60 s), from
  its checkpoint (F1 fix). Logs: `tenant_task_lock_busy` while waiting, then `agent_run_resumed`.
- **A run still stuck in `running`** (the message itself was lost, or the wait budget ran out):
  since Milestone 5 the task reconciler re-publishes it after
  `NEXUS_TASK_RECOVERY_AGENT_STALE_SECONDS` (default 5 min; a lost approval resume included) and,
  if every re-publication vanishes, ends it `failed` (`recovery_exhausted`, audited). The owner
  of the run or a manager can still cancel it; a run whose heartbeat is older than two minutes
  is cancelled at once. `tenant_task_lease_lost` in a worker log means a worker stopped its own
  work because it could not renew its lease (Redis unreachable); the work is retried.
- **Approvals:** pending requests expire after `NEXUS_AGENT_APPROVAL_TTL_SECONDS` (default 24 h)
  when someone lists or decides approvals; the run then ends `timed_out` (`approval_expired`).
  If `approval_resume_failed` is returned, the decision stands; the task reconciler re-publishes
  the resume (Milestone 5), or the run can be cancelled and started again.
- **Tools:** `NEXUS_MCP_SERVERS_FILE` must be the same file on the api, the agent-worker and the
  agent-resume-worker (approved tool calls run there); a bad file stops startup. Rotate a tool
  token by changing its `NEXUS_MCP_*` variable and restarting all three. A workspace can switch tools off (`tools_enabled: false`) without the operator.
- **Evaluations:** one active run per workspace; a long dataset occupies one agent-worker for its
  whole duration (task lock up to 2 h).
- **Kill switches per workspace:** `agents_enabled: false` and `tools_enabled: false` in the
  workspace settings (owners and admins, audited).

## Production deployment requirements

> **G2.19 status.** A single-host production stack now exists
> (`deploy/compose/docker-compose.prod.yml`, [deployment.md](deployment.md)) and was run
> locally with `NEXUS_ENV=production`: TLS at the web server, Secure cookies, https origins,
> Qdrant over TLS with split keys, one `beat`, migrations as a job. Still **not verified**:
> a public host, secrets from a secret store, managed services, backups, load, failover.

- TLS in front of the API. `NEXUS_AUTH_COOKIE_SECURE=true` (startup refuses `false` in staging
  or production) and `NEXUS_AUTH_ALLOWED_ORIGINS` set to the real web origins.
- `NEXUS_SIGNUP_ENABLED=false` unless self-signup is intended (it's the default).
- Secrets from a secret store: database passwords, `NEXUS_CSRF_SECRET`,
  `NEXUS_JWT_SIGNING_KEY`, the Redis password, broker credentials, S3 keys, both Qdrant keys.
- Qdrant over TLS (`https://` URL, server-side `QDRANT__SERVICE__ENABLE_TLS` and certificates);
  the read-only key only in the api, the admin key only in the worker.
- Broker credentials restricted to Nexus processes (publishers are a trust boundary).
- Exactly one `beat`. Run `nexus migrate` as a job before rolling out API and worker.
- A backup role and schedule (above); log shipping for the JSON logs.
- Not done in M1: load testing, HA/failover tests, managed-service configuration, alerting.

## Known limitations (accepted)
- Fleet-wide session revocation is tenant by tenant until platform tooling exists.
- RabbitMQ publishers remain a trust boundary.
- Task bodies must stay idempotent across the commit/completion-marker crash window.
- Enqueue tenant tasks only after the caller's transaction commits.
- No email delivery: invitation tokens are handed over out of band. No MFA or SSO yet.
- Failed invitation acceptances are audited tenant-less (not visible to tenant admins).
- The operator password reset audits only the named tenant, although it revokes sessions in
  every tenant.
