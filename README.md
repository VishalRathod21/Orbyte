<p align="center">
  <img src="frontend/public/og-image.png" alt="Orbyte: your organization's knowledge, connected, verified, and ready" width="820">
</p>

# Orbyte

**A private AI knowledge workspace you host yourself: answers grounded in your own documents,
with citations, agents under human approval, and an audit trail.**

Orbyte is a multi-tenant platform for retrieval-augmented generation (RAG). A team uploads its
documents, asks questions, and gets answers built only from passages retrieved from its own
workspace, each with the source it came from. When the documents do not hold the answer, Orbyte
says so instead of guessing. It runs entirely on your own machine with local models: by default
nothing is sent to an outside AI provider.

> **Status (2026-12-06): release candidate RC1, accepted as a _local_ release candidate with
> documented limitations.** Everything here was built and verified on one workstation, and the
> CI workflow in this repository is green. A reduced, read-only cloud demo is prepared and
> rehearsed locally. **There is no publicly reachable demo yet** (see [Public demo](#public-demo)),
> and the project is not claimed to be production-ready.

---

## Contents

[Why](#why-orbyte) · [Features](#features) · [Architecture](#architecture) ·
[Technology](#technology-stack) · [Request flow](#request-and-data-flow) ·
[Security](#multi-tenant-security-and-workspace-isolation) · [RAG pipeline](#rag-pipeline-and-models) ·
[Agents](#agents-approvals-and-recovery) · [Quick start](#quick-start) ·
[Configuration](#configuration) · [Running it](#running-with-docker-compose) ·
[Public demo](#public-demo) · [Backups](#backup-and-restore) ·
[Testing](#testing-and-validation) · [Limitations](#known-limitations) ·
[Roadmap](#roadmap) · [License](#license-and-contributing)

## Why Orbyte

Teams want to ask questions of their own documents without handing those documents to a
third party, and without an assistant that invents answers. Three things make that hard:

- **Trust in the answer.** A fluent answer that the documents do not support is worse than no
  answer. Orbyte builds answers only from retrieved passages, checks them against those passages,
  shows the sources, and declines when the evidence is missing.
- **Keeping workspaces apart.** Several teams on one installation must never see each other's
  data. Orbyte enforces this in the database itself, not only in application code.
- **Letting software act safely.** An agent that can call tools needs limits, human approval for
  anything with side effects, and a guarantee that a crash never repeats an action.

## Features

| Area | What it does |
|---|---|
| **Knowledge bases** | Upload plain-text and Markdown documents (up to 10 MiB). They are split, embedded on the CPU by a local model, screened for instruction-like text, and can be quarantined, re-indexed or deleted. |
| **Grounded RAG** | Answers come only from the asking workspace's passages, with numbered citations you can open. Unsupported answers are declined (`insufficient_evidence` / `no_evidence`). Saved conversations and streamed answers. |
| **Model gateway** | One gateway to local models through Ollama (external providers only if an operator configures them), with per-route deadlines, a circuit breaker, budgets and a usage ledger. |
| **Agents** | Workspace-defined assistants: `rag_qa` (retrieve, then answer) and `tool_loop` (plan, act, repeat) with step, tool-call and time limits, checkpoints and events. |
| **Tools** | Tools from MCP servers that the operator registers, with an allow-list per agent and schema validation of arguments. |
| **Governance** | Tools that need approval pause the run until a person with the approval permission decides. Retention schedules, legal holds, user erasure, and a deletion ledger so a restored backup deletes again what was deleted. |
| **Audit** | Security-relevant events (sign-ins, uploads, trust changes, agent runs, approvals, purges) recorded per workspace and shown in the app. |
| **Evaluations** | Datasets, evaluation runs and stored results for retrieval and answer quality. |
| **Observability** | Health and readiness endpoints, JSON logs with request correlation, an optional Prometheus `/metrics` endpoint, and a read-only operational check that a scheduler can alert on. |
| **Access** | Sessions, invitations by link, six roles (owner, admin, developer, member, approver, viewer), API keys with a role and an expiry. |

## Architecture

One host, Docker Compose. Only the web server has a published port.

```mermaid
flowchart LR
    B([Browser]) -- HTTPS --> W[web<br/>nginx: app + same-origin proxy]
    W -- "/v1, /readyz" --> A[api<br/>FastAPI]

    subgraph workers [Background workers - Celery]
        WK[worker<br/>scheduler tick, reconciler]
        IW[ingest-worker<br/>split, embed, screen]
        AW[agent-worker<br/>agent runs, evaluations]
        RW[agent-resume-worker<br/>runs after an approval]
        RT[retention-worker<br/>purges, deletion ledger]
        BT[beat<br/>one scheduler]
    end

    A --> PG[(PostgreSQL 16<br/>row-level security)]
    A --> RD[(Redis<br/>rate limits, leases)]
    A --> MQ[[RabbitMQ<br/>task queues]]
    A --> QD[(Qdrant<br/>vectors, internal network)]
    A --> S3[(SeaweedFS<br/>uploaded files, S3 API)]
    A --> OL[Ollama<br/>llama3.2:3b, internal network]

    MQ --> WK & IW & AW & RW & RT
    BT --> MQ
    IW --> PG & QD & S3
    AW --> PG & QD & OL
    RW --> PG & OL
    RT --> PG & QD & S3
    RT -- "write-ahead purge intents (HTTPS)" --> LG[(Deletion ledger<br/>separate S3 store)]
```

- **One origin.** The browser talks only to `web`, which serves the built app and forwards
  `/v1/…` to the API. There is no second origin and no CORS.
- **Internal networks.** Qdrant and Ollama sit on networks with no route out.
- **Separate roles per process.** The API never runs migrations; the retention worker is the only
  process with purge credentials; approval resumes have their own worker so they are never queued
  behind new runs.

Design decisions are recorded in 49 architecture decision records in [docs/adr/](docs/adr/).

A second, much smaller hosting profile exists for a public demo without a server of your own:
the API alone behind an edge worker, read-only, with sample documents
([Public demo](#public-demo), [deploy/cloud-demo/](deploy/cloud-demo/README.md)).

## Technology stack

| Layer | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic 2, SQLAlchemy 2 (async) with asyncpg, Alembic, structlog |
| Background work | Celery 5 on RabbitMQ 4.0, Redis 7.4 for locks, leases, rate limits and results |
| Data | PostgreSQL 16 (row-level security, `citext`, `pgvector` extension), Qdrant 1.20 for vectors, SeaweedFS 4.50 for files (S3 API) |
| Models | Ollama 0.40 with `llama3.2:3b` (default); `qwen3:14b` as an opt-in profile for tool-using agents; FastEmbed 0.9.1 (ONNX Runtime) with `BAAI/bge-small-en-v1.5`, 384 dimensions |
| Security | Argon2id password hashing, Ed25519-signed access tokens, opaque refresh tokens, CSRF tokens |
| Frontend | React 18, TypeScript 5.9, Vite 6, Tailwind CSS 3, TanStack Query, React Router 7 |
| Edge | nginx (non-root), TLS, strict Content-Security-Policy |
| Tooling | uv, Ruff, mypy (strict), import-linter, pytest, Testcontainers, Vitest, Playwright, gitleaks |
| Packaging | Docker (multi-stage, non-root, read-only root file system), Docker Compose |

The agent runtime is the project's own (bounded steps, checkpoints in PostgreSQL); it does not
use LangGraph.

## Request and data flow

**Asking a question**

```mermaid
sequenceDiagram
    participant U as Browser
    participant W as web (nginx)
    participant A as api
    participant Q as Qdrant
    participant P as PostgreSQL
    participant M as Ollama
    U->>W: POST /v1/rag/query (session, CSRF)
    W->>A: forward (same origin, real client address)
    A->>P: authenticate, set workspace context (RLS)
    A->>A: embed the question (local model)
    A->>Q: search this workspace's vectors only
    A->>P: load the passages (trusted documents only)
    A->>M: answer from the passages inside source blocks
    A->>A: validate the answer against its citations
    A->>P: usage and audit records
    A-->>U: answer + citations, or a decline
```

**Uploading a document:** the API stores the file in object storage and a row in PostgreSQL,
then publishes a task. The ingest worker splits it, embeds the chunks, screens them, and writes
vectors to Qdrant. The document shows "Queued", then "Ready".

## Multi-tenant security and workspace isolation

- **Row-level security, enabled and forced,** on every table that holds workspace data (48
  tables). Even the table owner cannot read across workspaces, and the application connects as a
  role that cannot bypass it.
- Each request and each background task runs in exactly one workspace's context. Vectors and
  files are separated per workspace as well.
- **Sessions:** short-lived signed access tokens; refresh tokens in `Secure`, `HttpOnly`,
  `SameSite=Strict` cookies; CSRF tokens; revocation is immediate and final.
- **Rate limits:** 30 sign-ins a minute per address, 5 sign-ups an hour, with growing delays for
  repeated failures. Self sign-up is off by default.
- **The web surface:** one public entry point, TLS, HSTS, a strict CSP, requests for any other
  host name refused, API documentation pages off in production.
- **Secrets:** generated on the machine; no default passwords; the stack refuses to start when one
  is missing.

More: [docs/release/SECURITY.md](docs/release/SECURITY.md),
[docs/identity-and-access.md](docs/identity-and-access.md),
[docs/security-headers.md](docs/security-headers.md).

> **Weak spot, stated plainly:** document screening for prompt injection is rule-based and caught
> 7 % of independently written attacks in the project's own evaluation. Treat uploaded documents
> as untrusted.

## RAG pipeline and models

1. **Ingestion:** split into chunks → embed with `BAAI/bge-small-en-v1.5` on the CPU → screen →
   store text in PostgreSQL and vectors in Qdrant.
2. **Retrieval:** embed the question, search only this workspace's vectors, skip quarantined
   documents, apply a relevance threshold.
3. **Answer:** the model sees the passages as untrusted data inside source blocks and must cite
   them; a decline uses a fixed marker.
4. **Validation:** cited sentences are checked against their sources before the answer is returned.

Model routes are configuration files, not code:

| Profile | Models file | Models | Memory for the whole stack |
|---|---|---|---|
| Public demo | [`deploy/llm/models.public-demo.toml`](deploy/llm/models.public-demo.toml) | `llama3.2:3b` only | about 5.4 GiB with two users |
| Workstation | [`deploy/llm/models.workstation-qwen.toml`](deploy/llm/models.workstation-qwen.toml) | plus `qwen3:14b` | about 13 GiB |

External model providers are off unless an operator configures them, and agents never use
external or quality-tier models regardless of workspace settings
([ADR-0044](docs/adr/0044-agent-runtime.md)). Details: [docs/rag.md](docs/rag.md),
[docs/llm-gateway.md](docs/llm-gateway.md), [docs/rag-trust.md](docs/rag-trust.md).

## Agents, approvals and recovery

- **Limits per agent:** steps, tool calls, wall-clock time, output tokens.
- **Approvals:** a tool marked as needing approval pauses the run. A person with the approval
  permission approves or rejects; the decision is audited.
- **Exactly-once side effects:** an approved call is claimed in the database before it is sent,
  so it is sent once even if two workers overlap or one crashes. If its outcome is unknown, that
  is recorded for a person to check; it is never silently repeated.
- **Recovery:** a worker killed mid-run resumes at the last checkpoint. A lost queue message is
  re-sent by a reconciler (after about 3 minutes for a queued run).

**Approval limitation.** Tool-using agents need `qwen3:14b`, which does not fit a 12 GB host.
The public-demo profile therefore has **no live approvals and no tool servers**; the app shows a
clearly labelled, **pre-recorded** demonstration made on a workstation instead
(`frontend/public/demo/approval-demonstration.webm`). Approvals are live in the workstation
profile. Details: [docs/agents.md](docs/agents.md), [docs/tools.md](docs/tools.md).

## Quick start

Prerequisites: Docker with Compose v2, [uv](https://docs.astral.sh/uv/) (it manages Python 3.12),
and Node.js 20 for the frontend.

```bash
git clone https://github.com/VishalRathod21/Orbyte.git && cd Orbyte

# 1. Secrets: a new .env with random values (never commit it)
uv run --project backend python scripts/generate_env.py

# 2. Development stack: database, queues, storage, vector store, API and workers
docker compose -f deploy/compose/docker-compose.yml --env-file .env --profile app up -d --build --wait

curl http://localhost:8080/healthz     # the API answers
curl http://localhost:8080/readyz      # database, Redis, broker and Qdrant answer

# 3. The app
cd frontend && npm ci && npm run dev    # http://127.0.0.1:5173
```

The embedding model and the answer model are downloaded once by their own jobs; see
[docs/documents.md](docs/documents.md) and [docs/rag-answer-quality.md](docs/rag-answer-quality.md).
Without an answer model the app still works: Ask returns the retrieved passages and says no model
is configured.

> **Naming.** The product is Orbyte. Commands, settings and image names keep the earlier `nexus`
> name on purpose (the `nexus` command, `NEXUS_*` variables, `nexus-backend`, `nexus-web`): they
> are identifiers that existing installations depend on.

## Configuration

Nothing secret lives in the repository. Use the example files:

| File | For |
|---|---|
| [`.env.example`](.env.example) | every secret and local setting; `scripts/generate_env.py` fills it with random values |
| [`deploy/compose/prod.env.example`](deploy/compose/prod.env.example) | non-secret production settings (host name, TLS mode, bind address) |
| [`deploy/public-demo/settings.env.example`](deploy/public-demo/settings.env.example) | the public-demo profile on a workstation |
| [`deploy/public-demo/secrets.additions.example`](deploy/public-demo/secrets.additions.example) | the two deletion-ledger keys to add by hand |
| [`deploy/public-demo/offsite.env.example`](deploy/public-demo/offsite.env.example), [`backup-store.env.example`](deploy/public-demo/backup-store.env.example) | where encrypted backup copies go |

Every variable is described in [docs/configuration.md](docs/configuration.md).

## Running with Docker Compose

**Production-like stack** (TLS, Secure cookies, one published port):
[docs/deployment.md](docs/deployment.md) and the operator's runbook
[docs/amd64-runbook.md](docs/amd64-runbook.md), where every step is marked as rehearsed or not.

**The public-demo profile on a Windows workstation** uses one script
([deploy/public-demo/README.md](deploy/public-demo/README.md)):

```powershell
$S = 'deploy\public-demo\orbyte-demo.ps1'; $H = 'C:\ProgramData\Orbyte'      # settings folder, outside the repository
powershell -NoProfile -ExecutionPolicy Bypass -File $S config -OrbyteHome $H  # validate; starts nothing
powershell -NoProfile -ExecutionPolicy Bypass -File $S start  -OrbyteHome $H  # about 60 s, waits until healthy
powershell -NoProfile -ExecutionPolicy Bypass -File $S check  -OrbyteHome $H  # exit 0 ok, 1 warnings, 2 critical
powershell -NoProfile -ExecutionPolicy Bypass -File $S stop   -OrbyteHome $H  # about 26 s, data kept
```

The script never builds, pulls or removes anything, and refuses to bind the site to anything but
`127.0.0.1`.

**Health checks**

| Check | Meaning |
|---|---|
| `GET /_web/healthz` on the site | the web server runs (nothing else) |
| `GET /readyz` on the site | database, Redis, broker and Qdrant answered |
| `orbyte-demo.ps1 check` | services, restarts, memory against limits, queues, readiness, backup age, disk |

**Troubleshooting**

| Symptom | Likely cause |
|---|---|
| "The Orbyte API is not reachable" (502) | the API is down or starting; run `start`, then `check` |
| The API container restarts in a loop | a production rule failed at start; its log names the variable |
| Sign-in answers 429 | more than 30 sign-ins a minute from one address; it clears within the minute |
| A document stays "Queued" | ingestion is one document at a time; a large one is ahead of it |
| An agent run stays "running" after a crash | start the stack; the run resumes after its lock lapses (about a minute) |

More: [docs/deployment.md](docs/deployment.md#troubleshooting).

## Public demo

**There is no public demo link yet.** A link will be added here only after the site has been
checked from an independent outside connection.

What is prepared is a **reduced, read-only demo** that needs no server of your own and no payment
card ([deploy/cloud-demo/](deploy/cloud-demo/README.md), [ADR-0050](docs/adr/0050-read-only-cloud-demo.md)).
It was rehearsed end to end on one workstation on 2026-12-06, with local stand-ins for every
hosted service. No hosting account exists yet, so nothing below has run in a real cloud.

<p align="center">
  <img src="docs/assets/cloud-demo/knowledge-base.png" alt="The demo's knowledge base: eight sample documents with their trust labels, one of them flagged" width="49%">
  <img src="docs/assets/cloud-demo/ask-sources.png" alt="A question in the demo with the passages retrieved for it, each naming its document" width="49%">
</p>
<p align="center"><em>Screenshots from the local rehearsal of the demo (a visitor account, passages-only mode).</em></p>

How it works:

- **One click, no account.** Each visitor gets an own temporary viewer account, created through
  Orbyte's ordinary invitation flow. No e-mail address, no password, nothing shared with others.
- **Public sample documents only:** eight short documents about an invented parcel depot
  ([deploy/cloud-demo/samples/](deploy/cloud-demo/samples/)). One of them deliberately tries to
  instruct the assistant, to show the screening.
- **Live:** reading the documents and their trust labels, asking questions, the passages found
  for each question with their citations, own conversations.
- **Switched off:** uploads, agents, tool calls, approvals, evaluations, sign-in, sign-up,
  password changes, member lists and workspace settings. The edge refuses them, and behind it the
  API refuses them again by role. The approvals walkthrough is a labelled recording.
- **Retrieval-only: no generated answers.** The demo is configured without an inference model.
  A question returns the relevant passages with their citations under the heading
  "Answer not generated — no inference model configured". The passages are excerpts from the
  sample documents, not AI-generated text, and neither the question nor the passages are sent
  to any model provider. The one model approved for a public demo is not offered by any free
  provider ([deploy/cloud-demo/SETUP.md](deploy/cloud-demo/SETUP.md), section 2). Generated
  answers, streaming and evidence-based refusals are part of the full product below.
- **It sleeps.** The API host stops when nobody visits; the first request then takes about a
  minute. There is no uptime promise.

The full product (uploads, agents, approvals, retention) runs with Docker Compose on your own
machine: see [Quick start](#quick-start).

## Backup and restore

```bash
# a verified dump (checksum, manifest, read back with pg_restore --list)
python deploy/backup/nexus_backup.py create --dir /var/backups/nexus -- docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env
# an encrypted copy elsewhere (gpg AES-256; uploaded, downloaded again and compared byte for byte)
python deploy/backup/nexus_backup_offsite.py upload --dir /var/backups/nexus --endpoint https://<s3-endpoint> --bucket <bucket> --credentials-file <file> --passphrase-file <file>
```

- Backups are kept 30 days. A backup taken before a deletion still contains the deleted data
  until it ages out.
- **Restore:** stop the application, restore into an empty database, migrate, **replay the
  deletion ledger**, then start. The replay deletes again whatever was deleted after the backup,
  before any traffic is served.
- The deletion ledger must live on a **separate** storage service. For a demo without one,
  [deploy/public-demo/local-ledger/](deploy/public-demo/local-ledger/) runs it on the same machine,
  which is **not** independent protection and says so.

Full procedure: [deploy/backup/README.md](deploy/backup/README.md).

## Testing and validation

All results below were measured on one workstation (Windows, Docker Desktop on WSL2). Dates are
when each was last run.

| Suite | Result | Date |
|---|---|---|
| Backend unit tests | **2,896 passed**, 0 failed, 2 skipped (an opt-in real-model group) | 2026-12-06 |
| Backend integration tests (Testcontainers: PostgreSQL, Redis, RabbitMQ, S3) | **1,306 passed**, 0 failed, 2 skipped (an opt-in evaluation group), as eight isolated shards | 2026-12-06 |
| GitHub Actions on `main` (lint, unit, eight integration shards, frontend, both image builds with a HIGH/CRITICAL vulnerability gate) | all jobs passed | 2026-12-06 |
| Unit suite run inside the release backend image | 2,849 passed, 0 failed, 2 skipped | 2026-12-05 |
| Frontend unit tests (Vitest) | **431 passed** in 22 files | 2026-12-06 |
| Cloud demo: edge worker tests | 20 of 20 | 2026-12-06 |
| Cloud demo: local rehearsal (API alone at 0.1 CPU and 512 MB, database without a superuser) | outside-in checks 44 of 44; refusals, rate limit and outages 19 of 19; Microsoft Edge walk 14 of 14 | 2026-12-06 |
| Production browser tests (Playwright, Microsoft Edge) on the release images | **12 of 12** | 2026-12-05 |
| Outside-in check of the web server (`scripts/verify_web.py`) | 121 of 121 with TLS at the web server; 119 of 119 behind a TLS proxy | 2026-12-05 |
| Concurrent workload (12 threads, three workspaces) | 110,799 requests, no stall, no cross-workspace leak | 2026-12-05 |
| Restore, then deletion-ledger replay, on the release images | 7 of 7 checks | 2026-12-05 |
| Stack memory with two concurrent users (public-demo profile) | peak 5,358 MiB against a 10 GiB limit | 2026-12-05 |

```bash
cd backend
uv run pytest tests/unit                              # no Docker needed
uv run pytest tests/integration -m integration        # needs Docker
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports
cd ../frontend && npm test && npm run build && npm run size
```

**Not verified:** any public host or hosting provider (the cloud demo was rehearsed with local
stand-ins only); ARM64 on real hardware; an 8 GB laptop; sustained load.

## Known limitations

- No public deployment has been verified. One workstation is not high availability.
- The prepared cloud demo is read-only and runs no background workers: no uploads, agents,
  approvals, evaluations or retention there, and its database keeps one stated deviation
  ([deploy/cloud-demo/README.md](deploy/cloud-demo/README.md)).
- No live approvals or tools in the public-demo profile (a recording instead).
- Only plain-text and Markdown uploads. One model request at a time on the CPU.
- Prompt-injection screening is weak. Tool results cannot be cited.
- No e-mail, no multi-factor sign-in, no single sign-on. Invitations are links you pass on.
- No agent editor in the app: agents are created through the API.
- Monitoring is a script and a manual check; the Prometheus and Grafana files are examples that
  have never been run.
- Four backend messages still say "Nexus" (the API document title, two tool errors, and the
  marker screening writes into excerpts).

The full list: [docs/release/README.md](docs/release/README.md#known-limitations).

## Roadmap

Only what is genuinely left:

1. Create the hosting accounts, deploy the read-only cloud demo, verify it from outside
   (`deploy/cloud-demo/verify_demo.mjs`), and add the link here.
2. Move the deletion ledger and encrypted backup copies to a separate storage provider.
3. An outside availability probe and alert delivery.
4. Validate ARM64 on real hardware and the 8 GB laptop profile.
5. Rebuild the release images from the current Dockerfiles (they include operating-system
   security updates that the accepted release images predate).
6. PDF and office document ingestion.
7. A stronger prompt-injection defence.
8. An agent editor in the app; citable tool results.

## Documentation

| Guide | Contents |
|---|---|
| [docs/release/README.md](docs/release/README.md) | product overview, what is live and what is demo-only, limitations |
| [docs/release/SECURITY.md](docs/release/SECURITY.md) | security and data handling |
| [docs/release/DEMO.md](docs/release/DEMO.md) | how to give a demo |
| [docs/release/RELEASE_NOTES.md](docs/release/RELEASE_NOTES.md) | release notes |
| [docs/release/TECHNICAL_WALKTHROUGH.md](docs/release/TECHNICAL_WALKTHROUGH.md) | the design explained end to end, with the trade-offs |
| [docs/deployment.md](docs/deployment.md), [docs/amd64-runbook.md](docs/amd64-runbook.md) | production stack and operator's runbook |
| [deploy/cloud-demo/README.md](deploy/cloud-demo/README.md) | the read-only cloud demo: design, limits, deployment order, what is and is not validated |
| [docs/operations.md](docs/operations.md) | process roles, migrations, operator commands, retention |
| [docs/configuration.md](docs/configuration.md) | every setting |
| [docs/api/](docs/api/) | API guide and reference |
| [docs/adr/](docs/adr/) | architecture decision records |

Some guides refer to validation reports under `docs/reports/`. Those are internal working
records with machine-specific evidence and are not part of this repository; the results that
matter are summarised above.

## License and contributing

Orbyte is licensed under the [Apache License, Version 2.0](LICENSE). Copyright 2026 Vishal Rathod.

Third-party components keep their own licences. [NOTICE](NOTICE) lists what the builds include
(two fonts under the SIL Open Font License, npm and Python packages, and, in the cloud-demo API
image only, an embedding model) and what Orbyte only connects to. The services in the Compose
files (PostgreSQL, Redis, RabbitMQ, Qdrant, SeaweedFS, Ollama) and the language models you pull
are not part of this repository and are not covered by Orbyte's licence; check their terms
before you deploy. Redis 7.4, for example, is not under an open-source licence.

The container images carry both documents in `/usr/share/doc/orbyte/`. Their
`org.opencontainers.image.licenses` label names Orbyte's own licence only.

Issues and suggestions are welcome. Before opening a pull request, run the quality checks above.
Unless you state otherwise, a contribution you submit is under the Apache License 2.0, as its
section 5 describes. Please report security problems privately to the repository owner rather
than in a public issue.
