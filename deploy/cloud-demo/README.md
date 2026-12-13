# Orbyte read-only cloud demo

A reduced, read-only, retrieval-only public demo of Orbyte that costs nothing and needs no
payment card: visitors ask questions about eight public sample documents and read the passages
Orbyte retrieves for them, each with its citation. No answer is generated. It is **not** the
complete product and does not pretend to be.

**Status: prepared and rehearsed on one machine. Not deployed.** No provider account exists yet.
Section 7 lists exactly what has and has not been validated.

## 1. What runs where

```mermaid
flowchart LR
    V([Visitor's browser]) -->|one origin, HTTPS| W["Vercel (or Cloudflare Pages)<br/>static app + edge proxy<br/>(api/edge.js)"]
    W -->|"/v1/*, /readyz<br/>edge key + visitor address"| A["API only<br/>free container host<br/>(api.Dockerfile)"]
    A --> P[(PostgreSQL<br/>managed, no superuser)]
    A --> Q[(Qdrant<br/>read-only key)]
    A --> R[(Redis<br/>sign-in limits)]
    A --> M[[RabbitMQ<br/>connected, unused]]
    A --> S[(Object storage<br/>sample files)]
    L([Operator's laptop]) -. "once: migrate, transfer, ingest samples" .-> P & Q & S & M
```

| Part | Here | Standard installation |
|---|---|---|
| Edge | Vercel serverless function (`api/edge.js`) or Pages worker with the same headers, CSP nonce and same-origin proxy | the `web` container (nginx) |
| API | the same code, alone, with the embedding model built into its image | plus five workers and a scheduler |
| Workers, scheduler | **none.** Run once from a laptop to ingest the samples | always on |
| Model | **none: retrieved passages only** (section 2, "Answers") | local model server |
| Deletion ledger, retention | not running (fixed sample data, no uploads) | retention worker and an independent store |

## 2. What a visitor can and cannot do

A visitor presses "Start the demo" on `/try-demo`. The worker invites a new address
(`visitor-<random>@<your domain>`) with the **viewer** role through Orbyte's ordinary
invitation flow, accepts it with a random password that is used once and never stored, and
passes the session cookies to the browser. Every visitor has an own account; nothing is shared.

| Allowed | Refused |
|---|---|
| read the sample documents and their trust labels | uploading, deleting or re-screening documents |
| ask questions and read the retrieved passages with their citations (no generated answer) | agents, tool calls, approvals, evaluations |
| own conversations: create, rename, delete | sign-in, sign-up, password change, API keys |
| | member and invitation lists (they contain addresses) |
| | workspace settings, audit log, direct model calls |

Enforced twice: the worker passes only an allow-list of API calls
(`WRITE_ALLOW`, `READ_DENY` in `pages/_worker.js`), and behind it the API applies the viewer
role's permissions as always. The API accepts requests only with the edge key
(`NEXUS_EDGE_KEY`), so it cannot be used around the worker.

**Disclosed on the site** (entry page, in-app banner and the Ask page itself): sample documents
only; uploads, agents and approvals are off; the demo is retrieval-only and generates no answer;
the server sleeps and wakes in about a minute; do not enter personal information; the approvals
walkthrough is a recording. Every question shows the heading
"Answer not generated — no inference model configured" above the retrieved passages, which are
described as excerpts from the documents, not as an AI-generated answer.

**Three layers keep it read-only.** The worker's allow-list; the viewer role in the API; and the
workspace's own policy, which `seed_demo.py` sets and reads back: agents and tools are switched
off for the workspace whoever asks. The worker also hands a session to the browser only after
the API has confirmed it is a viewer of the demo workspace and of nothing else; otherwise the
visitor gets an error page and no cookie.

That agents and tools are refused **because of these controls and not because no model is
configured** is tested separately (`backend/tests/integration/test_demo_policy.py`): the test
workspace has a working model and working tool servers, runs succeed, and then a viewer is
refused by authorization and every role by the policy `seed_demo.py` applies, with the refusal
naming the policy whether or not a model is available.

**Answers.** The only model approved for a public Orbyte demo is Llama 3.2 3B. On 2026-12-06 no
free provider served it (SETUP.md, section 2, with sources): the demo therefore runs **without a
model**. A question returns the retrieved passages with their citations and trust labels, and
the answer is marked as not generated. `preflight.py` refuses every setting that looks like
inference configuration, `render.yaml` has none, and `verify_demo.mjs` fails if an answer is
generated. Nothing is sent to any external inference provider, and the
workspace's external-inference opt-in stays off. A different model needs the owner's decision
and a change to `preflight.py`, `render.yaml` and this section.

## 3. What this profile gives up, stated plainly

- **No background work.** Nothing uploaded could be processed, nothing is purged, no lost-message
  recovery runs. Acceptable only because visitors cannot upload and the data is fixed.
- **Private networks are gone.** The database, Redis, Qdrant and the broker are internet endpoints
  protected by TLS and credentials. In the standard installation Qdrant has no route out at all.
- **Secrets live in several provider dashboards.** Each provider is part of the trust boundary.
- **The demo host's password is a secret of the site.** Whoever obtains it controls the demo
  workspace (public samples only), not any other workspace.
- **Database: one stated deviation.** See section 5.
- **Free plans can change or disappear**, and idle services are suspended or deleted (section 8).

ADR-0044 is untouched: agents cannot run here at all, and no agent content goes to an external
provider.

## 4. Files

| File | Purpose |
|---|---|
| `../../vercel.json`, `../../api/edge.js` | Vercel deployment config and edge proxy function |
| `vercel/assemble.mjs`, `vercel/edge.test.mjs` | prepares `frontend/dist` + `api/_shell.html` for Vercel; unit tests (`node --test deploy/cloud-demo/vercel/`) |
| `vercel.env.example` | the settings of the site on Vercel |
| `pages/_worker.js` | shared edge worker policy (`createWorker`): proxy, headers and CSP nonce, read-only rules, visitor entry |
| `pages/static/` | `_routes.json`, `_headers` (for `/assets/*`), `try-demo.css` |
| `pages/assemble.mjs` | copies those into a finished `frontend/dist` for Cloudflare Pages |
| `pages/local-server.mjs` | runs the worker on this machine (rehearsal, tests) |
| `pages/worker.test.mjs` | 21 tests: `node --test deploy/cloud-demo/pages/worker.test.mjs` |
| `pages.env.example`, `api.env.example` | the settings of the site (Pages) and of the API (Render) |
| `preflight.py` | checks both settings files before anything is entered at a provider; fails closed |
| `SETUP.md` | provider checklist, every setting described, free-plan limits with sources |
| `api.Dockerfile`, `render.yaml`, `../../render.yaml` | the API image and its Render Blueprint settings |
| `models.example.toml` | a model route, **unused**: kept for a future approved route |
| `../postgres/bootstrap-managed.sql`, `-finish.sql` | database roles without a superuser |
| `transfer_schema.py` | moves a migrated, empty schema to the managed database |
| `seed_demo.py`, `samples/` | workspace, demo host, sample documents, inference opt-in |
| `verify_demo.mjs` | 48 outside-in checks of a running demo, among them that it is retrieval-only |

## 5. Database: why the migrations run elsewhere

A managed PostgreSQL 16 has no superuser. PostgreSQL 16 gives the role that creates a role an
`ADMIN` membership in it that the creator cannot revoke. Migration 0029 refuses to run while
anybody but the migration role is a member of `nexus_dispatch` or administers it. On a managed
database that can never be satisfied, and the migrations must not be weakened to allow it.

So: migrate a throw-away local database where a superuser exists, then move the empty schema.

1. Local source (any PostgreSQL 16 with pgvector): `bootstrap.sql` as superuser, then
   `nexus migrate`.
2. Managed target, as the provider's account role: `bootstrap-managed.sql`.
3. `transfer_schema.py --source ... --target ...`. It restores every object under its real
   owner, applies the privileges of the definer-owned functions as their owners, compares the
   two schemas statement by statement, and runs `bootstrap-managed-finish.sql`.

**The deviation you accept:** the provider's account role keeps `ADMIN` on the seven `nexus_*`
roles. It could grant itself their privileges. The application never receives that role's
credentials; treat them like a superuser password. Everything else is verified identical:
ownership, grants, row-level security policies, role attributes and memberships.

Later schema changes need the same procedure with a data migration plan. For a demo with fixed
sample data, the simple path is a new, empty database and a fresh seed.

## 6. Deployment order (for when the accounts exist)

Nothing here has been done. Each step that touches a provider needs the owner.

0. **Read `SETUP.md`.** It is the checklist for this section: what to choose at each provider,
   every setting, and the limits of the free plans. Run `preflight.py` on your two settings
   files before step 5 and again before step 8.
1. **Accounts** (no card): PostgreSQL (choose version 16), Qdrant, Redis, RabbitMQ, object
   storage, Render, Vercel. No model provider.
2. **Secrets** on a laptop, outside the repository: `uv run --project backend python
   scripts/generate_env.py --output <folder>/secrets.env` gives the CSRF secret and the JWT key.
   Generate the edge key and the two demo passwords separately (32+ random bytes each).
3. **Database**: section 5. Use the provider's direct endpoint, not the pooled one, and
   verify its certificate from the laptop too (`?sslmode=verify-full&sslrootcert=system`).
4. **Vector store**: create an admin key (laptop only) and a read-only key (API).
5. **API**: create the service from `render.yaml` with `NEXUS_SIGNUP_ENABLED=true` for now.
   Check `https://<api>/healthz` answers and `https://<api>/readyz` answers 403.
6. **Seed**, from the laptop: start the two workers against the cloud services
   (`nexus worker --queues=ingest,ingest_bulk --pool=threads --concurrency=1` with the admin
   vector key, and `nexus worker --queues=default,evals`; both with
   `PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt`, or they refuse the database), run `seed_demo.py --signup`, stop the
   workers, set `NEXUS_SIGNUP_ENABLED=false` on the API and redeploy it.
7. **Site (Vercel)**: import this repository on Vercel (Root Directory `.`). `vercel.json`
   automatically installs `frontend/`, runs `npm run build && npm run size`, and runs
   `deploy/cloud-demo/vercel/assemble.mjs` to wire `api/edge.js` and `api/_shell.html`. Add the
   six Environment Variables from `vercel.env.example` in Vercel Project Settings, then set
   `NEXUS_AUTH_ALLOWED_ORIGINS` on Render to the Vercel `https://…` URL and redeploy Render.
   (Alternatively, for Cloudflare Pages, use `deploy/cloud-demo/pages/assemble.mjs dist` and
   `pages.env.example`.)
8. **Verify from outside**: `node deploy/cloud-demo/verify_demo.mjs https://<site>` with
   `ORBYTE_VERIFY_API_URL=https://<api>`. Every check (48) must pass before the link is
   published.
9. **Keep-alive and backup**: section 8.

## 7. What has been validated, and what has not

**Rehearsed on one workstation on 2026-12-06** (`docs/reports/release-completion/`): the worker
through a local stand-in for Pages; the API alone, limited to 0.1 CPU and 512 MB, against a
database prepared exactly as in section 5 on a PostgreSQL 16 with a non-superuser `CREATEROLE`
account role; local Redis, RabbitMQ, Qdrant and an S3 server; a fake model.

| Validated locally | Result |
|---|---|
| Worker: headers, nonce, proxy, read-only rules, visitor entry, failures | 20 of 20 tests |
| Database bootstrap without a superuser, transfer, comparison | schema identical (5,635 statements) |
| API starts and is ready with no workers; refuses everything without the edge key | yes |
| Seeding through the real upload and ingestion path | 8 documents, screening flagged the untrusted one |
| Outside-in verification through the worker | 44 of 44 |
| The API's own refusals behind the edge, rate limit on entry, outages of each service | 19 of 19 |
| Timings at 0.1 CPU | visitor entry 1.0 s, first answer 2.5 s, later answers 0.7 s |
| API memory after use | 395 MiB of 512 MiB |

**Rehearsed again on 2026-12-06 in production mode** (commit after RC4): the API image started
with `NEXUS_ENV=production` and exactly the settings of `render.yaml`, every backing service
reachable **only over TLS** (PostgreSQL with plain logins refused, at that time with
`ssl=require`, since replaced by `ssl=verify-full`; `rediss://`,
`amqps://`, `https://` for the vector store and the object store), on new containers and a new
database built by the procedure of section 5.

| Validated locally, production mode and TLS | Result |
|---|---|
| Section 5 from nothing: migrate, managed bootstrap over TLS, transfer, comparison; second run refused | schema identical (5,635 statements) |
| API start to live at 0.1 CPU / 512 MB; readiness with no workers | 28 to 31 s; ready |
| Seeding with the two workers, twice (second run changes nothing) | 8 documents; agents and tools switched off and read back |
| Outside-in verification through the worker over HTTPS, no model | 44 of 44; passages only |
| API memory after use | 395 MiB of 512 MiB |
| Defect found and fixed | the result-backend address needs `?ssl_cert_reqs=required` over TLS, or the seeding workers do not start |

The certificates came from a throw-away local authority, so this does not prove that each
provider's public certificate chain is accepted.

**Found in that rehearsal and closed since:** the PostgreSQL connection was encrypted with
`?ssl=require` but did not verify the server's certificate. The API image now requires
`?ssl=verify-full` and verifies the certificate chain and the host name against its public
certificate authorities; it refuses to start with anything weaker. Redis, the broker, the
vector store and the object store already rejected an untrusted certificate. The driver's
exact behaviour and the positive and negative tests are in SETUP.md section 5.

**Not validated: needs real accounts.**

- Cloudflare Pages itself: `_routes.json`, `_headers` for `/assets/*` (including removing the
  `Access-Control-Allow-Origin` header Pages adds), the 10 ms CPU limit, how `Set-Cookie` with
  the `__Host-` prefix passes, streaming duration, and the terms for the 20 MB recording.
- The container host: building `api.Dockerfile` there (the model download at build time was not
  run locally), the real wake-up time, behaviour of long streamed answers, restarts.
- The managed database: `CREATE EXTENSION vector` as the account role, TLS parameters in the
  URL, and whether its account role really behaves like the emulated one.
- Qdrant Cloud: read-only keys on the free cluster, and the version offered.
- Managed Redis with a single database, managed RabbitMQ over TLS, object storage with the
  classic checksum setting.
- PostgreSQL 16 must be chosen when the database is created (the provider's default is newer);
  the transfer tools are version 16.
- Any real browser against the real site. A public URL does not exist.

## 8. Staying alive, and backup

| Risk | Consequence | Mitigation |
|---|---|---|
| Vector cluster unused for a week | suspended; deleted after four weeks | a scheduled outside check that asks one question weekly (`verify_demo.mjs` does) |
| Broker: no message published or consumed for two months | instance deleted after a warning e-mail. An open connection does **not** count | publish one message every month: run `seed_demo.py` again from the laptop with the two workers (it changes nothing and re-checks the workspace) |
| Vector store keys | database keys expire after 90 days by default | choose "no expiry" or note the date; an expired read-only key makes every question fail |
| Redis idle 30 days | archived | any visitor entry uses it |
| Container host asleep | first request takes about a minute | disclosed on the site; an uptime monitor on `/healthz` (never `/readyz`, which wakes the database) can keep it awake within the monthly hours |
| Provider withdraws its free plan | that part stops | this file and `render.yaml` are the whole configuration; nothing is locked in |

Backup: the sample data is in this repository, so a lost demo is rebuilt by repeating section 6.
Visitor accounts and their questions are not backed up and may be deleted at any time. Remove
them by creating a new, empty database and seeding again.

## 9. Rehearsing it yourself

```bash
node --test deploy/cloud-demo/pages/worker.test.mjs
cd frontend && npm run build && node ../deploy/cloud-demo/pages/assemble.mjs dist && cd ..
# with ORBYTE_API_ORIGIN, ORBYTE_EDGE_KEY, ... in the environment (pages.env.example):
node deploy/cloud-demo/pages/local-server.mjs --dist frontend/dist --port 8790
node deploy/cloud-demo/verify_demo.mjs http://127.0.0.1:8790
```

`local-server.mjs` is a stand-in for Pages on `127.0.0.1` only. It is not a way to host the demo.
