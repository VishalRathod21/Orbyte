# Public demo: provider setup checklist and settings

For the person who creates the accounts. Read [README.md](README.md) first: it says what the
demo is, what it gives up and in which order things are deployed. This file is the detail for
that order: what to choose at each provider, every setting, and the limits of the free plans.

**Status: nothing is deployed and no account exists.** Provider facts were read from the
providers' own pages on **2026-12-06**; free plans change, so read the linked page again before
you rely on a figure. "Not stated" means the page does not say.

## 1. Decisions to take before you create anything

| Decision | Why it is yours |
|---|---|
| **Accept the database deviation, or stop.** On a managed PostgreSQL the provider's account role keeps `ADMIN` on the seven `nexus_*` roles and could grant itself their privileges (README section 5). | It cannot be avoided without a superuser, and no free database without a card offers one. Acceptable for public sample data only. |
| **Accept a demo without generated answers, or choose another model.** | Section 2. |
| **Use Backblaze B2 for the sample files only.** | Section 3.7. The deletion ledger is not part of this demo. |

## 2. Answers: no approved model is available at no cost

The only model approved for a public Orbyte demo is Llama 3.2 3B. On 2026-12-06:

| Provider | Finding | Source |
|---|---|---|
| Groq | `llama-3.2-3b-preview` was shut down on 2025-04-14. | console.groq.com/docs/deprecations |
| Cloudflare Workers AI | `@cf/meta/llama-3.2-3b-instruct` is marked deprecated; from 2026-11-20 requests fail with HTTP 410. | developers.cloudflare.com/changelog/post/2026-11-05-planned-model-deprecations/ |
| OpenRouter | `meta-llama/llama-3.2-3b-instruct:free` has no endpoint; the paid variant needs credits. | openrouter.ai/api/v1/models/meta-llama/llama-3.2-3b-instruct:free/endpoints |
| Hugging Face, Cerebras | no free credits; model not offered. | huggingface.co/docs/inference-providers/pricing, inference-docs.cerebras.ai/models/overview |

Not checked: Together, NVIDIA. No live call was made to any provider.

**So the demo is retrieval-only.** A question returns the retrieved passages with citations and
trust labels, under the heading "Answer not generated — no inference model configured". The
passages are excerpts from the documents, not generated text. Nothing is sent to an inference
provider, and the workspace's external-inference opt-in stays off.

Three things hold this in place:

- `preflight.py` refuses, on the API's file and on the site's, every setting whose name looks
  like inference configuration (a model, a route, a provider key), known to Orbyte or not;
- `render.yaml` and `api.env.example` contain no such setting (a unit test compares them with
  the preflight's list);
- `verify_demo.mjs` fails if the deployed API returns a generated answer.

If you approve a different model later, that is a change to `preflight.py`, `render.yaml` and
the README, with its own review: which provider, what it logs, its limits, and the opt-in with
`seed_demo.py --external-inference on`. Orbyte's gateway has fixed endpoints for two external
providers only (Groq and Gemini); any other provider is a code change.

## 3. Provider checklist

Create the accounts yourself, without a payment card. Do not add a card "to verify": at several
providers a card turns overage into charges. Keep every password and key in a password manager
and in your two settings files **outside the repository**.

### 3.1 Neon (PostgreSQL)

- Create one project. **Choose PostgreSQL 16** (the default is newer; the transfer tools are
  version 16). Region near the API host.
- Use the **direct** host name (`ep-…`), never the pooled one (`ep-…-pooler`): pooling in
  transaction mode drops the session settings that row-level security relies on.
- Then follow README section 5 from your laptop: local source database, `bootstrap-managed.sql`
  as the Neon role, `transfer_schema.py`. Enable `vector` and `citext` first
  (`CREATE EXTENSION`), as the Neon role.
- The API gets only `nexus_app`'s address, ending in exactly `?ssl=verify-full`. The Neon
  role's password never leaves your laptop.
- **Every connection to the database verifies its certificate and host name** (section 5,
  "Database TLS"). On your laptop that means:
  - `psql`, `bootstrap-managed.sql` and `transfer_schema.py` (PostgreSQL 16 client tools): end
    the address with `?sslmode=verify-full&sslrootcert=system`;
  - the two seeding workers (the standard backend image): the same `NEXUS_DATABASE_URL` as the
    API, and `-e PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt` on `docker run`. Without it
    the workers refuse to connect, which is the intended failure.

| Free plan | Value |
|---|---|
| Storage; compute; egress | 1 GB per project; 100 CU-hours a month; 5 GB a month. Over the limit compute is suspended; data is kept |
| Suspend | after 5 minutes idle (fixed); wakes in a few hundred milliseconds |
| Connections | 112 at the smallest size, 7 reserved. The API uses a small pool |
| TLS | required by Neon, which recommends `verify-full`; its certificates chain to a public root (ISRG Root X1); server name indication required. Orbyte's API uses `ssl=verify-full` (section 5) |
| Restore | 6 hours of history. Not a backup |
| Roles | the default role is a member of `neon_superuser` (CREATEDB, CREATEROLE, BYPASSRLS, REPLICATION), not a superuser |
| Card | not stated as required |

Sources: neon.com/docs/introduction/plans, /docs/manage/roles, /docs/connect/connection-pooling,
/docs/connect/connect-securely, /docs/introduction/scale-to-zero,
/docs/postgresql/postgres-version-policy, /docs/import/migrate-from-postgres.

**Not known until the account exists:** whether the Neon role may run `CREATE EXTENSION vector`,
whether `SET ROLE` and the grants in `bootstrap-managed.sql` behave as in the local stand-in
(Neon documents that its role cannot run `ALTER OWNER`; the transfer restores objects *as* their
owner instead, which was rehearsed, but not on Neon). Run the read-only queries in the private
evidence file for the deviation before you transfer anything.

### 3.2 Qdrant Cloud (vector store)

- Create one free cluster. Note the URL (`https://…:6333`).
- Create **two database keys**: one with full access (laptop only, for seeding) and one
  **read-only** (the API). **Set no expiry, or note the date**: keys expire after 90 days by
  default, and an expired read-only key makes every question fail.
- The API refuses to start with any access level other than `read_only`.

| Free plan | Value |
|---|---|
| Size | 1 node, 0.5 vCPU, 1 GB memory, 4 GB disk |
| Idle | **suspended after 1 week unused, deleted after 4 weeks** |
| Backups | none scheduled; manual snapshots only |
| Card | not needed |

Sources: qdrant.tech/documentation/cloud/create-cluster/, /cloud/authentication/, /cloud/backups/.
**Not known:** whether read-only keys are offered on the free cluster (the page does not say).
If they are not, stop: the API must not hold a key that can write.

The collection is created by the ingest worker when you seed: 384 dimensions, cosine distance
(the pinned BGE small model). You create nothing by hand.

### 3.3 Upstash (Redis)

- Create one database, TLS on (it always is). Copy the `rediss://` address.
- It has **one logical database**: both Redis settings use `/0`.
- `NEXUS_CELERY_RESULT_BACKEND` is the same address with `?ssl_cert_reqs=required` at the end.

| Free plan | Value |
|---|---|
| Commands | 500,000 a month; then every command fails |
| Data; request size | 250 MB; 10 MB |
| Idle | archived after 30 days without use, after warning e-mails |
| Card | not stated as required; adding one converts the database to pay-as-you-go |

Sources: upstash.com/pricing/redis, /docs/redis/commands/connection/select,
/docs/redis/troubleshooting/max_daily_request_limit, /docs/redis/help/faq.

### 3.4 CloudAMQP (RabbitMQ)

The demo needs a broker for two things only: the two workers that ingest the sample documents
once, and the API's readiness check, which opens a connection. Visitors never publish a message.

- Create one free instance ("Little Lemur"). Copy the `amqps://` address.

| Free plan | Value |
|---|---|
| Limits | 20 connections, 100 queues, 1 million messages a month |
| Idle | **deleted after two months without a published or consumed message**, after a warning e-mail. An open connection does not count |
| TLS | `amqps://`, port 5671 |
| Card | not needed |

Sources: cloudamqp.com/plans/, cloudamqp.com/docs/faq.html.
**Monthly duty:** run `seed_demo.py` again from the laptop with the two workers started. It
changes nothing, checks the workspace, and its task traffic counts as use.

### 3.5 Render (the API)

- New web service from this repository, Docker runtime, **free** plan, with the values of
  `render.yaml` (Dockerfile `deploy/cloud-demo/api.Dockerfile`, context `backend`, health check
  `/healthz`, auto-deploy off). Enter the settings of `api.env.example`.
- First deploy with `NEXUS_SIGNUP_ENABLED=true`, seed, then set it to `false` and redeploy.
- Check: `https://<api>/healthz` answers 200; `https://<api>/readyz` answers 403 without the
  edge key.

| Free plan | Value |
|---|---|
| Size | 0.1 CPU, 512 MB. The API used 395 MiB in the rehearsal: little headroom |
| Sleep | after 15 minutes without requests; about one minute to wake; may restart at any time |
| Hours; bandwidth; builds | 750 instance hours a month per workspace; 5 GB; 500 build minutes. Without a card, exceeding bandwidth suspends the service for the month |
| Build | from the Dockerfile; 120-minute limit. The build downloads the 67 MB embedding model |
| Health check | 5-second timeout; a deploy is cancelled if not healthy in 15 minutes |
| Shutdown | SIGTERM, then SIGKILL after 30 seconds. The API finishes within 20 |
| Disk | none that persists. The API needs none |
| Streaming limit; card | not stated |

Sources: render.com/docs/free, /docs/docker, /docs/health-checks, /docs/deploys,
/docs/build-pipeline, /docs/blueprint-spec.

### 3.6 Vercel (the site) — or Cloudflare Pages

**Vercel (recommended):**

- Import this repository as a new Vercel project with **Root Directory** `.` (repository root).
  The root `vercel.json` sets `installCommand`, `buildCommand` (`npm run build && npm run size`
  and `deploy/cloud-demo/vercel/assemble.mjs`), `outputDirectory` (`frontend/dist`), static
  security headers, and rewrites to `api/edge.js`.
- In Vercel **Project Settings → Environment Variables** (Production), add the six values from
  `deploy/cloud-demo/vercel.env.example`; mark `ORBYTE_DEMO_HOST_PASSWORD` and `ORBYTE_EDGE_KEY`
  as sensitive. Set them before the first deployment.
- Then set `NEXUS_AUTH_ALLOWED_ORIGINS` on the Render API to your Vercel origin
  (`https://<your-project>.vercel.app`, no trailing slash) and redeploy the Render service.

| Vercel Hobby plan | Value |
|---|---|
| Execution (`maxDuration`) | `vercel.json` sets `120` s on `api/edge.js` (covers Render's ~1-minute cold wake-up and SSE streaming; Hobby limit is 300 s with Fluid Compute) |
| Invocations | 1,000,000 / month; static `/assets/*` are served directly from CDN without invoking `api/edge.js` |
| Static headers | Set in `vercel.json` for `/assets/*`, `/demo/*`, `/licenses/*`, and root static files; dynamic CSP style nonces are set per response by `api/edge.js` |

**Alternative — Cloudflare Pages:**

- New Pages project on this repository. Build command
  `cd frontend && npm ci && npm run build && node ../deploy/cloud-demo/pages/assemble.mjs dist`,
  output directory `frontend/dist`. `assemble.mjs` puts `_worker.js` there.
- Settings, Variables and Secrets, for **Production**: the six values of `pages.env.example`;
  the password and the edge key as encrypted secrets. Set them before the first deployment.
- Then set `NEXUS_AUTH_ALLOWED_ORIGINS` on the API to the site's address and redeploy the API.

| Free plan | Value |
|---|---|
| Worker requests | 100,000 a day (shared with Workers), then error 1027. Static files do not count |
| Per request | 10 ms CPU, 128 MB, 50 subrequests (starting a visitor session uses 3) |
| Streaming | no time limit while the visitor is connected |
| Builds | 500 a month, 20 minutes each, files up to 25 MiB (the recording is 20 MB) |
| `_headers` | not applied to worker responses: the worker sets every header itself |
| Card | not stated |

Sources: vercel.com/docs/functions/limitations, vercel.com/docs/project-configuration; developers.cloudflare.com/pages/functions/pricing/, /workers/platform/limits/,
/pages/functions/advanced-mode/, /pages/configuration/headers/, /pages/platform/limits/.

### 3.7 Backblaze B2 (sample files)

Used for the eight sample documents only, and only while seeding: the upload stores them and
the ingest worker reads them once. The running API never reads the store (rehearsed: every
outside check passes with the store switched off), but it needs the settings to start, and a
later re-seed needs the files. **The deletion ledger is not kept here or anywhere in this demo:**
visitors cannot upload or delete, no purge process runs, and the API starts in production mode
without ledger settings (they are required only for a process that holds the purge role).
A deployment with real data needs the ledger on an independent store first.

- Create one **private** bucket. Create an application key **restricted to that bucket**.
- Endpoint `https://s3.<region>.backblazeb2.com`; the region is the middle part.
- Keep `AWS_REQUEST_CHECKSUM_CALCULATION` and `AWS_RESPONSE_CHECKSUM_VALIDATION` at
  `when_required`.

| Free plan | Value |
|---|---|
| Storage; download | 10 GB; free up to three times the stored amount a month |
| S3 interface | HTTPS only, signature version 4; object tagging is rejected (Orbyte does not use it) |
| Card; daily caps | not stated on the current pages |

Sources: backblaze.com/cloud-storage/pricing, backblaze.com/docs/cloud-storage-call-the-s3-compatible-api,
/docs/cloud-storage-application-keys. **Not known:** whether the account needs a card or a
phone number, and whether the checksum setting is needed (their pages do not mention it; it was
rehearsed against a different S3 server). If B2 turns out to need a card, stop and report.

### 3.8 Keep-alive (optional)

An uptime monitor that requests `https://<api>/healthz` every 5 minutes keeps the API awake
within the 750 monthly hours. **Never point it at `/readyz` or at the site's `/readyz`:** that
wakes the database every time and spends its monthly compute. The weekly question the vector
store needs comes from `verify_demo.mjs`, run from any machine.

## 4. Every setting

Check your two files with `python deploy/cloud-demo/preflight.py --api-env … --site-env …`.
It prints names only, never values, and refuses any name not listed here.

### 4.1 The API (Render)

| Name | Secret | Value or source |
|---|---|---|
| `NEXUS_ENV` | no | `production` |
| `NEXUS_LOG_FORMAT`, `NEXUS_LOG_LEVEL` | no | `json`; `INFO` |
| `NEXUS_SIGNUP_ENABLED` | no | `false` (`true` only while seeding) |
| `NEXUS_AUTH_COOKIE_SECURE` | no | `true` |
| `NEXUS_AUTH_ALLOWED_ORIGINS` | no | the site's origin, `https://…`, one value, no slash |
| `NEXUS_EDGE_KEY` | **yes** | you generate it, 32 bytes or more; the site holds the same value |
| `NEXUS_DATABASE_URL` | **yes** | `postgresql+asyncpg://nexus_app:…@<direct host>/<database>?ssl=verify-full` (exactly this ending) |
| `NEXUS_REDIS_URL` | **yes** | `rediss://default:…@<host>:6379/0` |
| `NEXUS_CELERY_RESULT_BACKEND` | **yes** | the same, ending `?ssl_cert_reqs=required` |
| `NEXUS_CELERY_BROKER_URL` | **yes** | `amqps://…` |
| `NEXUS_S3_ENDPOINT_URL`, `NEXUS_S3_BUCKET`, `NEXUS_S3_REGION` | no | from the bucket |
| `NEXUS_S3_ACCESS_KEY_ID`, `NEXUS_S3_SECRET_ACCESS_KEY` | **yes** | the bucket-restricted key |
| `AWS_REQUEST_CHECKSUM_CALCULATION`, `AWS_RESPONSE_CHECKSUM_VALIDATION` | no | `when_required` |
| `NEXUS_QDRANT_URL` | no | `https://…:6333` |
| `NEXUS_QDRANT_API_KEY` | **yes** | the **read-only** key |
| `NEXUS_QDRANT_ACCESS` | no | `read_only` |
| `NEXUS_EMBEDDING_THREADS` | no | `1` |
| `NEXUS_CSRF_SECRET`, `NEXUS_JWT_KEY_ID`, `NEXUS_JWT_SIGNING_KEY` | **yes** (the id is not) | `scripts/generate_env.py --output <file outside the repository>` |

The host sets `PORT`. The image sets the embedding model's location and offline mode.
The image also sets `PGSSLROOTCERT` to its public certificate authorities.
Never set on the API: any model setting, `NEXUS_DATABASE_MIGRATION_URL`,
`NEXUS_PURGE_DATABASE_URL`, `NEXUS_MCP_SERVERS_FILE`, `NEXUS_EMBEDDING_PROVIDER`, and nothing
that replaces the certificate authorities or switches verification off (`PGSSLROOTCERT`,
`PGSSLMODE`, `SSL_CERT_FILE`, `AWS_CA_BUNDLE` and similar). `preflight.py` refuses them.

### 4.2 The site (Vercel or Cloudflare Pages)

| Name | Secret | Value |
|---|---|---|
| `ORBYTE_API_ORIGIN` | no | the API's address, `https://…`, no slash |
| `ORBYTE_DEMO_TENANT_SLUG` | no | the workspace, for example `larkspur-demo` |
| `ORBYTE_DEMO_GUEST_EMAIL_DOMAIN` | no | a domain you control, where no real mailbox can exist |
| `ORBYTE_DEMO_HOST_EMAIL` | no | the account that invites visitors (admin of the demo workspace only) |
| `ORBYTE_DEMO_HOST_PASSWORD` | **yes** | 16 characters or more |
| `ORBYTE_EDGE_KEY` | **yes** | the same value as `NEXUS_EDGE_KEY` |

### 4.3 Only on your laptop, never at a provider

| Name | Used by |
|---|---|
| the Neon role's address (`?sslmode=verify-full&sslrootcert=system`) | `bootstrap-managed.sql`, `transfer_schema.py` |
| passwords of `nexus_owner`, `nexus_app`, `nexus_purge` (you choose them) | `bootstrap-managed.sql` |
| the Qdrant key with full access | the ingest worker while seeding |
| `ORBYTE_SEED_API_URL`, `ORBYTE_SEED_OWNER_EMAIL`, `ORBYTE_SEED_OWNER_PASSWORD` | `seed_demo.py` |

## 5. What the free plans mean for this demo

Measured in the production-mode rehearsal of 2026-12-06 (one workstation, local services):

| Quantity | Measured | Limit it counts against |
|---|---|---|
| Redis commands for one complete outside check (several visitor sessions and questions) | 21 | 500,000 a month |
| Redis commands and broker connections while nobody visits (200 s) | 0 and 0 | same; broker 20 connections |
| Redis commands for a liveness request; for a readiness request | 0; 1 | same |
| Worker subrequests to start a visitor session | 3 | 50 per request |
| API memory after use | 395 MiB | 512 MB |
| API start to live at 0.1 CPU | 28 to 31 s | Render health check: 15 minutes |
| An open browser tab | one readiness request a minute: one Redis command, one broker connection, one database query | keeps the database awake while the tab is open |

Not measured: the same on the real hosts; load from many visitors at once; the 10 ms worker CPU
limit; real wake-up times.

**Database TLS: the certificate and the host name are verified.** The API reaches PostgreSQL
across the internet, so encryption alone is not enough: it must also know that the server is
the database. How that is done, exactly:

- The database driver is asyncpg. It reads the mode from the address's `ssl` parameter (libpq's
  name `sslmode` is **not** read by this driver) and its trusted authorities from the
  `PGSSLROOTCERT` environment variable.
- The address ends in `?ssl=verify-full`. The driver then requires a certificate signed by one
  of those authorities, checks that it was issued for the host name in the address, and never
  falls back to an unencrypted connection.
- The cloud image sets `PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt`, Debian's public
  bundle (package `ca-certificates`, already part of the base image). No private authority and
  nothing provider-specific is in the image. The build fails if the bundle is missing.
- Enforced three times: `preflight.py` accepts exactly `?ssl=verify-full` and no second TLS
  parameter; the image's start script refuses to start otherwise, or when the bundle is
  missing or empty (exit status 78, a message that names the setting and never its value);
  and the driver itself refuses to connect without a root bundle.

Tested on 2026-12-06 against isolated local services, with the new image:

| Case | Result |
|---|---|
| Trusted authority, matching host name | connects; the server reports the session as TLS 1.3 |
| Authority the image does not trust | refused (certificate verification) |
| Trusted authority, host name not in the certificate | refused (certificate verification) |
| Server that offers no TLS | refused; the server saw no session |
| Bundle missing, empty, or unset | the container does not start |
| `ssl=require`, `verify-ca`, `prefer`, `disable`, no parameter, `sslmode=verify-full`, two parameters | the container does not start |

Redis, the broker, the vector store and the object store already rejected an untrusted
certificate (tested the same day).

Not proven until the account exists: that Neon's real certificate chain verifies against the
image's bundle. Neon documents a public root, so it should; if it does not, the API will refuse
to connect rather than connect unverified. The standard self-hosted profiles are not affected:
there PostgreSQL is on a private Docker network, and neither the standard image nor the
Compose files set any of this.

**The demo stops by itself if nobody looks after it:** the vector cluster is suspended after one
idle week and deleted after four; the broker instance is deleted after two idle months; the
vector keys may expire after 90 days. Section 3 says what to do for each.

**Backup and restore:** none of the free plans gives a usable backup (6 hours of database
history, no vector-store backups). The sample data is in this repository: a lost demo is
rebuilt by repeating the deployment order. Visitor accounts and questions are not backed up.

## 6. What needs your approval before deployment

1. The database deviation (section 1).
2. A demo without generated answers, or a named model with its own review (section 2).
3. Creating the seven accounts, without a card, and entering secrets there. Only you do this.
4. Each external step of README section 6, in order, ending with `verify_demo.mjs` passing
   every check (48) against the real address from a machine that is not the office workstation.
5. Publishing the link.
