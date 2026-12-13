<p align="center">
  <img src="frontend/public/og-image.png" alt="Orbyte: your organization's knowledge, connected, verified, and ready" width="820">
</p>

<h1 align="center">Orbyte</h1>

<p align="center">
  <strong>A private, multi-tenant AI knowledge workspace — grounded RAG with verifiable citations, human-approved agents, and database-enforced tenant isolation.</strong>
</p>

<p align="center">
  <a href="https://orbyte-lilac.vercel.app/try-demo">
    <img src="https://img.shields.io/badge/Live_Demo-orbyte--lilac.vercel.app-0F766E?style=for-the-badge" alt="Live Demo">
  </a>
  <a href="https://github.com/VishalRathod21/Orbyte/actions/workflows/ci.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/VishalRathod21/Orbyte/ci.yml?branch=main&style=for-the-badge&label=CI" alt="CI Status">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-Apache_2.0-2563EB?style=for-the-badge" alt="Apache 2.0 License">
  </a>
  <img src="https://img.shields.io/badge/Python-3.12_%7C_FastAPI-3776AB?style=for-the-badge" alt="Python 3.12 and FastAPI">
  <img src="https://img.shields.io/badge/Frontend-React_18_%7C_TypeScript-1D4ED8?style=for-the-badge" alt="React 18 and TypeScript">
</p>

---

Orbyte is a multi-tenant platform for **retrieval-augmented generation (RAG)** and **governed AI workflows**. Teams upload documents, ask questions, and receive responses built strictly from passages retrieved inside their own workspace — every claim traced to its source. When supporting evidence is absent, Orbyte explicitly declines rather than guessing.

> [!NOTE]
> **Live Public Demo:** **[orbyte-lilac.vercel.app/try-demo](https://orbyte-lilac.vercel.app/try-demo)** — Verified with **48 / 48** outside-in checks on `2026-12-13` (hosted on **Vercel** + **Render** + Neon PostgreSQL 16 + Qdrant Cloud + Upstash Redis + CloudAMQP + Backblaze B2).
>
> The public demo runs in **read-only, retrieval-only mode** (returns cited excerpts without an external LLM model; free-tier API wake-up takes ~60 s after inactivity). For full document uploads, local LLM answer generation via Ollama, live tool approvals, and deletion-ledger backups, run the **Self-Hosted Docker Compose** stack below.

---

## Contents

[Why Orbyte](#why-orbyte) ·
[Core Capabilities](#core-capabilities) ·
[Architecture](#architecture) ·
[Technology Stack](#technology-stack) ·
[Request Flow](#request-and-data-flow) ·
[Security & Isolation](#multi-tenant-security-and-workspace-isolation) ·
[RAG & Agent Governance](#rag-pipeline-and-agent-governance) ·
[Quick Start (Self-Hosted)](#quick-start-self-hosted) ·
[Live Cloud Demo](#live-cloud-demo) ·
[Backups & Restore](#backup-and-restore) ·
[Testing & Validation](#testing-and-validation) ·
[Known Limitations & Roadmap](#known-limitations) ·
[Documentation](#documentation) ·
[License](#license-and-contributing)

---

## Why Orbyte

Organizations want AI search and automation over internal documents without leaking workspace data to third parties or trusting hallucinated answers. Orbyte is engineered around three guarantees:

- **Evidence-grounded answers:** Responses are constructed strictly from retrieved workspace passages, validated against citations, and declined (`insufficient_evidence` / `no_evidence`) when evidence is missing.
- **Database-enforced isolation:** Multi-tenancy is enforced via forced PostgreSQL Row-Level Security (RLS) across workspace tables alongside per-workspace vector filtering and object keys — never relying solely on application checks.
- **Bounded, auditable actions:** Tool-using agents operate under step, tool-call, output, and wall-clock budgets, pause for explicit human approval on sensitive calls, and guarantee at-most-once execution across crashes.

---

## Core Capabilities

| Area | Capability |
|---|---|
| **Knowledge Bases** | Plain-text and Markdown uploads (up to 10 MiB), deterministic chunking, CPU embedding (`BAAI/bge-small-en-v1.5`), prompt-injection screening, quarantine, re-indexing, and purge workflows. |
| **Grounded RAG** | Workspace-scoped vector retrieval with numbered, inspectable source citations, strict evidence checks, saved conversation history, and SSE streaming. |
| **Model Gateway** | Local-first routing via Ollama (`llama3.2:3b`, optional `qwen3:14b`; external providers opt-in only), per-route deadlines, circuit breaking, budgets, and usage accounting. |
| **Agent Runtime** | Custom checkpointed runtime (`rag_qa` and `tool_loop`) with bounded execution, PostgreSQL state checkpoints, and crash-resilient task reconciliation (no LangGraph dependency). |
| **Tool & MCP Integration** | Operator-registered MCP tool servers with per-agent allow-lists and strict JSON-schema argument validation. |
| **Governance & Compliance** | Human-in-the-loop tool approvals, retention schedules, legal holds, user erasure, and a write-ahead deletion ledger so backup restores never resurrect deleted records. |
| **Audit & Evaluations** | Per-workspace audit log for auth, ingestion, trust status, agent runs, approvals, and purges; stored evaluation datasets and metrics. |
| **Observability** | Structured JSON logging with correlation IDs, `/healthz` and `/readyz` probes, optional Prometheus `/metrics`, and automated operational diagnostics. |
| **Identity & RBAC** | Argon2id credentials, Ed25519 JWTs, `HttpOnly`/`Secure`/`SameSite=Strict` cookies, link invitations, scoped API keys, and 6 roles (`owner`, `admin`, `developer`, `member`, `approver`, `viewer`). |

---

## Architecture

Orbyte ships in two deployment topologies: a **self-hosted full stack** (Docker Compose) and a **zero-cost read-only cloud demo** (Vercel + Render).

### 1. Self-Hosted Full Stack (Docker Compose)

Single-host production topology where only `web` exposes a public port:

```mermaid
flowchart LR
    B([Browser]) -- HTTPS --> W[web<br/>nginx: SPA + same-origin proxy]
    W -- "/v1, /readyz" --> A[api<br/>FastAPI]

    subgraph workers [Background Workers - Celery]
        WK[worker<br/>scheduler tick, reconciler]
        IW[ingest-worker<br/>split, embed, screen]
        AW[agent-worker<br/>agent runs, evaluations]
        RW[agent-resume-worker<br/>approval resume queue]
        RT[retention-worker<br/>purges, deletion ledger]
        BT[beat<br/>singleton scheduler]
    end

    A --> PG[(PostgreSQL 16<br/>Row-Level Security)]
    A --> RD[(Redis<br/>rate limits, leases)]
    A --> MQ[[RabbitMQ<br/>task queues]]
    A --> QD[(Qdrant<br/>internal network)]
    A --> S3[(SeaweedFS<br/>S3 object storage)]
    A --> OL[Ollama<br/>llama3.2:3b, internal network]

    MQ --> WK & IW & AW & RW & RT
    BT --> MQ
    IW --> PG & QD & S3
    AW --> PG & QD & OL
    RW --> PG & OL
    RT --> PG & QD & S3
    RT -- "write-ahead purge intents (HTTPS)" --> LG[(Deletion ledger<br/>independent S3 store)]
```

### 2. Cloud Demo Topology (Vercel + Render)

Serverless edge proxy + stateless container API backed by managed TLS services:

```mermaid
flowchart LR
    V([Visitor Browser]) -- "HTTPS (same origin)" --> VC["Vercel Edge + CDN<br/>(vercel.json + api/edge.js)"]
    VC -- "/v1/*, /readyz<br/>X-Nexus-Edge-Key" --> RN["Render Web Service<br/>(Dockerfile -> FastAPI)"]
    RN -- "?ssl=verify-full" --> NE[(Neon PostgreSQL 16<br/>nexus_app RLS role)]
    RN -- "read-only key" --> QD[(Qdrant Cloud)]
    RN -- "rediss://" --> UP[(Upstash Redis)]
    RN -- "amqps://" --> AMQ[[CloudAMQP RabbitMQ]]
    RN -- "HTTPS S3v4" --> B2[(Backblaze B2)]
```

- **Same-origin edge:** The browser communicates only with Vercel (`orbyte-lilac.vercel.app`) or `nginx` — cookies remain `SameSite=Strict` with no browser CORS exposure.
- **Process isolation:** The runtime API connects as `nexus_app` (non-owner, non-superuser, cannot bypass RLS), never runs migrations, and holds no purge credentials.
- **49 Architecture Decision Records:** Documented in [docs/adr/](docs/adr/).

---

## Technology Stack

| Layer | Technologies |
|---|---|
| **Backend API** | Python 3.12, FastAPI, Pydantic 2, SQLAlchemy 2 (async) + `asyncpg`, Alembic, `structlog` |
| **Async & Queues** | Celery 5, RabbitMQ 4.0 (`amqps`), Redis 7.4 (`rediss`) for leases, rate limits & results |
| **Storage & Search** | PostgreSQL 16 (RLS, `citext`, `pgvector`), Qdrant 1.20, SeaweedFS / Backblaze B2 (S3 API) |
| **Models & Embeddings** | FastEmbed 0.9.1 / ONNX Runtime (`BAAI/bge-small-en-v1.5`, 384 dims); Ollama 0.40 (`llama3.2:3b`, optional `qwen3:14b`) |
| **Auth & Crypto** | Argon2id password hashing, Ed25519-signed access tokens, opaque refresh tokens, CSRF validation |
| **Frontend & Edge** | React 18, TypeScript 5.9, Vite 6, Tailwind CSS 3, TanStack Query, React Router 7, Vercel Edge (`api/edge.js`) / nginx |
| **Quality & Tooling** | `uv`, Ruff, `mypy` (strict), `import-linter`, `pytest`, Testcontainers, Vitest, Playwright, Trivy, `gitleaks` |

---

## Request and Data Flow

**Querying documents**

```mermaid
sequenceDiagram
    participant U as Browser
    participant W as Edge (nginx / api/edge.js)
    participant A as API (FastAPI)
    participant Q as Qdrant
    participant P as PostgreSQL (RLS)
    participant M as Ollama (Self-Hosted)

    U->>W: POST /v1/rag/query (session cookie + CSRF)
    W->>A: forward (edge key + client IP)
    A->>P: authenticate & bind workspace context (SET LOCAL)
    A->>A: embed question (BAAI/bge-small-en-v1.5)
    A->>Q: vector search scoped to tenant_id
    A->>P: fetch non-quarantined passages under RLS
    A->>M: synthesize answer strictly from source blocks (if configured)
    A->>A: verify citations against retrieved spans
    A->>P: record usage & audit event
    A-->>U: SSE stream (citations + answer or decline)
```

**Ingesting documents:** Uploaded files are written to S3 object storage and PostgreSQL, then dispatched to Celery (`ingest` queue), where chunks are embedded, screened for injection heuristics, and indexed into Qdrant before transitioning from `Queued` to `Ready`.

---

## Multi-tenant Security and Workspace Isolation

- **Forced PostgreSQL RLS:** Enabled and `FORCE`d on all 48 workspace-scoped tables; runtime queries run as `nexus_app`, which cannot bypass policies even on its own queries.
- **Role separation:** Dedicated Postgres roles separate schema ownership (`nexus_owner`), runtime API access (`nexus_app`), ledger/retention purge (`nexus_purge`), and task dispatch (`nexus_dispatch`).
- **Hardened sessions:** Short-lived Ed25519 bearer access tokens paired with `__Secure-nexus_refresh` (`HttpOnly`, `Secure`, `SameSite=Strict`) and `__Host-nexus_csrf` cookies.
- **Abuse controls:** Sliding-window Redis rate limiting (30 sign-ins/min per IP, 5 sign-ups/hour), backoff on repeated failures, and disabled self sign-up in production demos.
- **Strict edge policies:** Per-response dynamic CSP style nonces (`script-src 'self'`), `X-Frame-Options: DENY`, HSTS, `Cross-Origin-Resource-Policy: same-origin`, and CORS removal on static assets.
- **Fail-closed startup:** Missing secrets, weak TLS (`ssl!=verify-full` in cloud mode), or disallowed environment combinations abort startup immediately.

Deep dives: [docs/release/SECURITY.md](docs/release/SECURITY.md) · [docs/identity-and-access.md](docs/identity-and-access.md) · [docs/security-headers.md](docs/security-headers.md)

> [!WARNING]
> **Known security boundary:** Built-in prompt-injection screening is rule-based and caught ~7% of independently crafted attacks in internal evaluations. Treat all uploaded documents as untrusted input.

---

## RAG Pipeline and Agent Governance

1. **Ingest:** Deterministic chunking → CPU embedding (`BAAI/bge-small-en-v1.5`) → rule-based injection screen → PostgreSQL + Qdrant.
2. **Retrieve:** Embed query → tenant-filtered Qdrant search → exclude quarantined documents → apply relevance cutoff.
3. **Generate (Self-Hosted):** Passages wrapped as untrusted source blocks → LLM must cite spans or output fixed decline markers.
4. **Validate:** Output citations verified against returned chunks prior to streaming to the client.

| Profile | Models File | Models | Memory Footprint |
|---|---|---|---|
| **Public Demo** | [`deploy/llm/models.public-demo.toml`](deploy/llm/models.public-demo.toml) | `llama3.2:3b` | ~5.4 GiB (2 concurrent users) |
| **Workstation** | [`deploy/llm/models.workstation-qwen.toml`](deploy/llm/models.workstation-qwen.toml) | `llama3.2:3b` + `qwen3:14b` | ~13 GiB |

### Agent Safety Guarantees

- **Bounded execution:** Enforced limits on loop steps, tool calls, output tokens, and total runtime.
- **Human approvals:** Mutating or sensitive tools pause execution until a user with the `approver` role approves or rejects.
- **At-most-once side effects:** Approved calls are claimed atomically in PostgreSQL before dispatch; ambiguous failures halt for human inspection rather than silently retrying.
- **Checkpoint recovery:** Worker crashes resume cleanly from the last persisted checkpoint; queue drops are recovered by the reconciler loop.

---

## Quick Start (Self-Hosted)

**Prerequisites:** Docker with Compose v2, [uv](https://docs.astral.sh/uv/) (manages Python 3.12), and Node.js 20+.

```bash
git clone https://github.com/VishalRathod21/Orbyte.git && cd Orbyte

# 1. Generate local environment secrets outside git
uv run --project backend python scripts/generate_env.py

# 2. Launch PostgreSQL, Redis, RabbitMQ, Qdrant, SeaweedFS, API, and Celery workers
docker compose -f deploy/compose/docker-compose.yml --env-file .env --profile app up -d --build --wait

# 3. Verify API liveness and backing dependency readiness
curl http://localhost:8080/healthz
curl http://localhost:8080/readyz

# 4. Start the frontend dev server (http://127.0.0.1:5173)
cd frontend && npm ci && npm run dev
```

Without an Ollama answer model configured, Ask still functions in retrieval-only mode and returns cited document excerpts. See [docs/configuration.md](docs/configuration.md) and [docs/deployment.md](docs/deployment.md) for all environment variables and production Compose guidance.

<details>
<summary><strong>Configuration Templates &amp; Workstation Profile</strong></summary>

| File | Purpose |
|---|---|
| [`.env.example`](.env.example) | Local development settings populated by `scripts/generate_env.py` |
| [`deploy/compose/prod.env.example`](deploy/compose/prod.env.example) | Non-secret settings for self-hosted production Docker Compose |
| [`deploy/public-demo/settings.env.example`](deploy/public-demo/settings.env.example) | Single-workstation public-demo profile ([orbyte-demo.ps1](deploy/public-demo/orbyte-demo.ps1)) |
| [`deploy/public-demo/secrets.additions.example`](deploy/public-demo/secrets.additions.example) | Deletion-ledger credentials |
| [`deploy/public-demo/offsite.env.example`](deploy/public-demo/offsite.env.example) | Encrypted offsite S3 backup configuration |

</details>

---

## Live Cloud Demo

Try the deployed read-only public demo directly:
- **Application:** **[https://orbyte-lilac.vercel.app](https://orbyte-lilac.vercel.app)**
- **One-Click Guest Entry:** **[https://orbyte-lilac.vercel.app/try-demo](https://orbyte-lilac.vercel.app/try-demo)**

<p align="center">
  <img src="docs/assets/cloud-demo/knowledge-base.png" alt="Demo knowledge base: eight sample documents with trust screening labels" width="49%">
  <img src="docs/assets/cloud-demo/ask-sources.png" alt="Demo Ask view: passages retrieved from workspace documents with citations" width="49%">
</p>
<p align="center"><em>Knowledge base (8 sample documents with trust screening) and passage-grounded citations in retrieval-only mode.</em></p>

### How the Cloud Demo Works

- **Ephemeral viewer sessions:** Clicking **Start the demo** provisions a private temporary `viewer` account (`visitor-<hex>@...`) through Orbyte's invitation flow — zero email signup, zero shared state between visitors.
- **Curated sample corpus:** Eight Markdown documents ([deploy/cloud-demo/samples/](deploy/cloud-demo/samples/)), including an intentionally adversarial sample (`supplier-notice-untrusted.md`) flagged by trust screening.
- **Strictly read-only & retrieval-only:** Writes, uploads, member lists, settings, signups, and agent runs are blocked both at the Vercel edge (`api/edge.js`) and by API RBAC (`403 demo_read_only`). Queries stream retrieved excerpts and citations under `"Answer not generated — no inference model configured"`.
- **Cold starts:** Free Render instances sleep after 15 minutes of inactivity (~60 s cold wake-up).

### Deploy Your Own Instance (Vercel + Render)

All deployment manifests and validation scripts live in the repository ([deploy/cloud-demo/README.md](deploy/cloud-demo/README.md), [deploy/cloud-demo/SETUP.md](deploy/cloud-demo/SETUP.md)):

1. **Provision 5 free managed services:** Neon PostgreSQL 16, Qdrant Cloud (admin + read-only keys), Upstash Redis (`rediss://`), CloudAMQP RabbitMQ (`amqps://`), and Backblaze B2 (private bucket + bucket-scoped key).
2. **Bootstrap & transfer PostgreSQL 16 RLS schema:** Run [`deploy/postgres/bootstrap-managed.sql`](deploy/postgres/bootstrap-managed.sql) and [`deploy/cloud-demo/transfer_schema.py`](deploy/cloud-demo/transfer_schema.py).
3. **Validate environment files locally (never commit secrets):**
   ```bash
   python3 deploy/cloud-demo/preflight.py --api-env <path>/api.env --site-env <path>/vercel.env --seeding
   ```
4. **Deploy Backend on Render:** Create a Docker Web Service from repo root ([Dockerfile](Dockerfile) / [render.yaml](render.yaml)) with `NEXUS_SIGNUP_ENABLED=true` temporarily and paste `<path>/api.env` into Render Environment Variables.
5. **Seed sample workspace & documents once:** Start temporary `ingest,ingest_bulk` and `default,evals` workers from your machine with `PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt`, run [`deploy/cloud-demo/seed_demo.py`](deploy/cloud-demo/seed_demo.py) `--signup`, stop the workers, then switch Render to `NEXUS_SIGNUP_ENABLED=false`.
6. **Deploy Frontend + Edge Proxy on Vercel:** Import the repository on Vercel with **Root Directory** `.` (empty) and **Framework Preset** `Other` ([vercel.json](vercel.json) + [api/edge.js](api/edge.js)), add the 6 variables from [`deploy/cloud-demo/vercel.env.example`](deploy/cloud-demo/vercel.env.example) for **Production**, update `NEXUS_AUTH_ALLOWED_ORIGINS` on Render to your Vercel origin, and redeploy.
7. **Verify outside-in (`48/48` checks):**
   ```bash
   ORBYTE_VERIFY_API_URL=https://<your-api>.onrender.com node deploy/cloud-demo/verify_demo.mjs https://<your-site>.vercel.app
   ```

---

## Backup and Restore

```bash
# Create & verify a checksummed PostgreSQL backup
python deploy/backup/nexus_backup.py create --dir /var/backups/nexus -- docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env

# Upload AES-256 GPG-encrypted archive to offsite S3 storage and verify byte-for-byte
python deploy/backup/nexus_backup_offsite.py upload --dir /var/backups/nexus --endpoint https://<s3-endpoint> --bucket <bucket> --credentials-file <file> --passphrase-file <file>
```

Restore procedure: stop traffic → restore into a clean database → run migrations → **replay the write-ahead deletion ledger** so previously erased records remain purged before traffic resumes. See [deploy/backup/README.md](deploy/backup/README.md).

---

## Testing and Validation

| Suite | Result | Verified Date |
|---|---|---|
| **Live Cloud Demo outside-in verification** (`verify_demo.mjs` against Vercel + Render) | **48 passed**, 0 failed | 2026-12-13 |
| **Vercel & Cloudflare edge adapter unit tests** (`edge.test.mjs`, `worker.test.mjs`) | **28 passed**, 0 failed | 2026-12-13 |
| **Storage & Backblaze B2 TLS tests** (`test_storage.py`, `test_storage_tls.py`) | **45 passed**, 0 failed | 2026-12-13 |
| **Cloud demo configuration & Docker tests** (`test_cloud_demo_files.py`, `test_cloud_demo_preflight.py`, `test_security_exceptions.py`) | **83 passed**, 0 failed | 2026-12-13 |
| **Backend unit test suite** | **2,896 passed**, 0 failed, 2 opted-out | 2026-12-06 |
| **Backend integration suite** (Testcontainers: PG, Redis, RabbitMQ, S3; 8 shards) | **1,306 passed**, 0 failed, 2 opted-out | 2026-12-06 |
| **Frontend unit tests (Vitest)** | **431 passed** across 22 files | 2026-12-06 |
| **Production E2E browser suite** (Playwright / Edge on release images) | **12 of 12 passed** | 2026-12-05 |
| **Nginx TLS security check** (`scripts/verify_web.py`) | **121 of 121 passed** | 2026-12-05 |
| **Concurrency isolation stress test** (12 threads, 3 tenants) | 110,799 requests, 0 leaks | 2026-12-05 |
| **Restore + deletion-ledger replay check** | **7 of 7 passed** | 2026-12-05 |

Run local verification checks:

```bash
# Backend checks
cd backend
uv run pytest tests/unit
uv run pytest tests/integration -m integration   # requires Docker
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports

# Frontend & Cloud-Demo edge checks
cd ../frontend && npm test && npm run lint && npm run build && npm run size
cd .. && node --test deploy/cloud-demo/pages/worker.test.mjs deploy/cloud-demo/vercel/edge.test.mjs
```

---

## Known Limitations

- **Cloud demo scope:** Read-only and retrieval-only (`no_model_configured`), no background workers running in the cloud host (no uploads, agents, evaluations, or retention sweeps), and managed PostgreSQL keeps one documented role-admin deviation ([deploy/cloud-demo/README.md](deploy/cloud-demo/README.md#5-database-why-the-migrations-run-elsewhere)).
- **Document formats & model concurrency:** Self-hosted ingestion supports plain-text and Markdown (`<= 10 MiB`), and CPU inference processes one request at a time.
- **Prompt-injection screening:** Rule-based classifier only (~7% recall on independent attacks); treat document content as untrusted.
- **Auth & UI gaps:** Link-based invitations only (no SMTP/MFA/SSO yet); agents are registered via API rather than an in-app visual builder; tool outputs cannot yet be cited directly.
- **Observability configs:** Example Prometheus and Grafana configurations exist in the repository but have not been validated under live alerting.

Full breakdown: [docs/release/README.md](docs/release/README.md#known-limitations).

## Roadmap

- Move the deletion ledger and encrypted backups to dedicated offsite storage in self-hosted production runbooks.
- Automated external availability probing and alert delivery.
- Validate ARM64 hardware builds and the 8 GB workstation profile.
- PDF and Office document ingestion pipelines.
- Stronger ML/classifier-backed prompt-injection defense.
- In-app agent editor and citable tool execution outputs.

---

## Documentation

| Guide | Contents |
|---|---|
| [docs/release/README.md](docs/release/README.md) | Product summary, live vs demo boundaries, and limitation details |
| [docs/release/SECURITY.md](docs/release/SECURITY.md) | Threat model, tenant isolation, TLS, and data lifecycle |
| [docs/release/TECHNICAL_WALKTHROUGH.md](docs/release/TECHNICAL_WALKTHROUGH.md) | End-to-end engineering walkthrough and trade-offs |
| [deploy/cloud-demo/README.md](deploy/cloud-demo/README.md) | Cloud demo architecture, seeding workflow, and verification |
| [deploy/cloud-demo/SETUP.md](deploy/cloud-demo/SETUP.md) | Free-tier provider setup checklist & TLS rules |
| [docs/deployment.md](docs/deployment.md) & [docs/amd64-runbook.md](docs/amd64-runbook.md) | Production Docker Compose & operator runbook |
| [docs/operations.md](docs/operations.md) & [docs/configuration.md](docs/configuration.md) | Worker roles, migrations, retention CLI, and full env reference |
| [docs/api/](docs/api/) & [docs/adr/](docs/adr/) | API guide and 49 Architecture Decision Records |

---

## License and Contributing

Orbyte is licensed under the [Apache License, Version 2.0](LICENSE). Copyright 2026 Vishal Rathod.

Third-party attributions and bundled licenses are documented in [NOTICE](NOTICE) (and embedded inside container images at `/usr/share/doc/orbyte/`). External backing services (`PostgreSQL`, `Redis`, `RabbitMQ`, `Qdrant`, `SeaweedFS`, `Ollama`, and downloaded model weights) remain subject to their respective licenses.

Contributions and issue reports are welcome — please run backend and frontend test/lint suites before opening a pull request. Report security vulnerabilities privately to the repository owner rather than via public issues.
