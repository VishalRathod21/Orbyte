# Deployment (G2.19)

How Nexus runs in production on one host with Docker Compose: the architecture, the settings,
and how to operate it. Decision record: [ADR-0037](adr/0037-production-web-server.md).
Browser security policy: [security-headers.md](security-headers.md).
Operator's step-by-step for the AMD64 public-demo profile (Milestone 7.2), with what was and was
not rehearsed: [amd64-runbook.md](amd64-runbook.md).

**What has been verified, and where.** Everything in this guide was run on one Windows
workstation (Docker Desktop, WSL2), bound to `127.0.0.1`, with a certificate from a private
test CA. It has **not** been run on a public host, on Linux bare metal, on the 8 GB laptop, with
a public certificate, behind a third-party load balancer (`proxy` mode was checked for its
startup validation only), or under load. Treat those as open until someone does them.

## Architecture

```
                      the only published ports
 Browser ──HTTPS──▶  web (nginx, non-root)  ──HTTP, edge_net──▶  api (FastAPI)
                     ├─ static app: /, /assets/*                  │
                     └─ same-origin proxy: /v1/*, /.well-known/*, │
                        /readyz                                   │
                                                                  ├─▶ postgres   (default network)
   worker, ingest-worker, agent-worker,                           │
   agent-resume-worker, beat ────────────────────────────────────┼─▶ redis      (default network)
   (Celery; no inbound connections)                               ├─▶ rabbitmq   (default network)
                                                                  ├─▶ seaweedfs  (default network)
                                                                  ├─▶ qdrant     (qdrant_net, internal, TLS)
                                                                  └─▶ ollama     (llm_net, internal; optional)
```

- **Public page.** `/` shows the landing page to signed-out visitors (G2.20) and sends
  signed-in ones to their workspace. It calls no API, so it works even while the API is down.
  `robots.txt` and `og-image.png` are served as static files.
- **Browser → web → app.** `web` serves the built single-page app. Any path that isn't a file
  or the API answers with the app's HTML, so reloading a nested URL works.
- **Browser → same-origin API.** The app calls `/v1/...` on its own origin; `web` forwards those
  to `api:8000`. There is no second origin, no CORS, and cookies are `SameSite=Strict`.
- **API → dependencies.** PostgreSQL (source of truth), Redis (rate limits, results), RabbitMQ
  (task queue), SeaweedFS (uploaded files), Qdrant (vectors) and, optionally, Ollama (local
  models). Qdrant and Ollama sit on internal networks with no route out.
- **Agent runs (Phase 5, ADR-0044)** execute in `agent-worker`, the only consumer of the
  `agents` queue; runs continuing after an approval execute in `agent-resume-worker`, the only
  consumer of `agents_priority` (Milestone 2.1). Both load the embedding model (one process, one
  run at a time) and call the local model through the gateway, so they need the same models file
  as the api (and the MCP servers file for tools) and, with `ollama.override.yml`, join
  `llm_net`. Without them, creating an agent is refused and a run
  fails with `agent_model_unavailable`; nothing is sent anywhere.
- **Nothing but `web` has a host port.** The API is reachable only through `web`.
- **TLS ends at `web`** (`NEXUS_WEB_TLS_MODE=terminate`), or at your own proxy in front of it
  (`proxy`). Inside the stack, traffic is plain HTTP on Docker networks, except Qdrant, which
  serves TLS because the backend requires it in production.

### Health and readiness

| Check | Where | What it proves |
|---|---|---|
| `GET /_web/healthz` on `web` | public, and the container's health check | nginx is running. **Nothing else.** It does not look at the API or any dependency. |
| `GET /healthz` on `api` | inside the stack only; the container's health check | The API process answers. No dependency is touched. |
| `GET /readyz` on `api` | inside the stack, and public through `web` | Database, Redis, broker and Qdrant each answered an authenticated check (the response lists each). Model runtime and object storage are not part of it. |
| Worker health checks | container health checks | The Celery worker answers a ping. |

- **`/readyz` is public through `web`** because the app needs it: every open tab asks once a
  minute and shows "Some Nexus services are unavailable" when it fails. `web` shares one
  answer for 5 seconds, so however many clients ask, the API runs at most one readiness
  check per 5 s (verified: 12 rapid requests, 1 backend check). The response names the four
  dependencies and their latency; it contains no addresses or credentials.
- The API's `/healthz` is not exposed.

To read readiness without the 5-second sharing, ask the API directly from the host:

```bash
docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env \
  exec api python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=10).read().decode())"
```

`web` starts and stays healthy while the API is down: static files are served, and API calls
answer `502` in the API's problem+json format until the API is back. `web` finds a restarted API
again without being restarted itself (verified).

## Files

| Path | Purpose |
|---|---|
| `deploy/compose/docker-compose.prod.yml` | The production stack. Self-contained; never combined with `docker-compose.yml`. |
| `deploy/compose/prod.env.example` | Non-secret settings to copy to `prod.env`. |
| `deploy/docker/web.Dockerfile`, `deploy/web/` | The `nexus-web` image: build, nginx configuration, startup script. |
| `scripts/generate_env.py` | Creates `.env` with random secrets and a signing key. |
| `scripts/generate_local_tls.py` | A private CA and certificates for a **local** trial. |
| `scripts/verify_web.py` | Checks a running `web` from outside (121 checks). |
| `scripts/check_compose_parity.py` | Fails when the development and production files drift. |

## First deployment

1. **Secrets.** On the server: `uv run --project backend python scripts/generate_env.py`.
   It writes `.env` with random values. Keep it readable by the deploying user only, back it up
   somewhere safe (losing the JWT key signs everyone out; losing database passwords locks you
   out of your own data), and never commit it. There are no default passwords anywhere: every
   secret is required, and Compose stops with the variable's name when one is missing.
2. **Settings.** `cp deploy/compose/prod.env.example deploy/compose/prod.env` and edit it.
3. **Certificates** in `NEXUS_TLS_DIR` (see [TLS](#tls)).
4. **Embedding model** (once; needs network):
   ```bash
   docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env \
     --profile models run --rm embedding-model-pull
   ```
   (Not run in G2.19: the test stack mounted an existing, verified model volume read-only.
   The job is the same one as in the development file.)
5. **Start.**
   ```bash
   docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env \
     up -d --build --wait
   ```
   Migrations and bucket creation run first as one-off jobs; the API starts only after both
   succeed.
6. **Verify from outside:** `python scripts/verify_web.py https://nexus.example.com --http-port 80`.
7. **First owner.** Set `NEXUS_PROD_SIGNUP_ENABLED=true`, restart the api, sign up, then set it
   back to `false` and restart. After that, people join by invitation (Settings → Members).
   Nexus sends no email: the inviter shares the link.

### Local models (optional)

Add `-f deploy/compose/ollama.override.yml --profile app` to every command, pull the model once
with its `ollama-model-pull` job, and mount a models file (see `deploy/llm/models.example.toml`
and [llm-gateway.md](llm-gateway.md)). Without a models file the app still works: Ask returns
the retrieved passages and says no answer model is configured.

## TLS

| Mode | Use it when | You provide |
|---|---|---|
| `terminate` | `web` is the edge | `NEXUS_TLS_DIR/web/tls.crt` (certificate plus chain) and `tls.key` |
| `proxy` | A load balancer or reverse proxy you run terminates TLS | `NEXUS_WEB_TRUSTED_PROXIES`: its address or range |
| `off` | Local evaluation without the production backend | nothing (not accepted by a production backend) |

- In every mode `NEXUS_TLS_DIR` also holds `ca.crt` and `qdrant/tls.crt`, `qdrant/tls.key`: the
  certificate for the internal name `qdrant`, signed by `ca.crt`. Use your own CA, or
  `scripts/generate_local_tls.py` for a trial.
- **File permissions.** The containers run as non-root users: `web` as uid 101, Qdrant as uid
  1000. Each must be able to read its key. Keep the directory itself closed to other users.
- **Renewal.** Replace the files and restart the service that reads them (`web` or `qdrant`).
  Nothing reloads certificates automatically.
- In `terminate` mode plain HTTP answers `308` to the HTTPS URL. If the HTTPS port isn't 443,
  set `NEXUS_WEB_HTTPS_PORT` and put the port in `NEXUS_PUBLIC_ORIGIN` as well.
- In `proxy` mode your proxy must send `X-Forwarded-For` and must itself redirect HTTP to HTTPS;
  `web` only ever sees plain HTTP from it.

## Environment variables

### `prod.env` (read by Compose)

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `NEXUS_IMAGE_TAG` | **yes** | – | Release tag of `nexus-backend` and `nexus-web`. |
| `NEXUS_PUBLIC_HOST` | **yes** | – | Host name users open. Other host names are refused. |
| `NEXUS_PUBLIC_ORIGIN` | **yes** | – | The same as an `https://` origin (with the port if not 443). The API checks `Origin` against it; the backend refuses `http://` here. |
| `NEXUS_WEB_TLS_MODE` | **yes** | – | `terminate` or `proxy`. |
| `NEXUS_WEB_BIND_ADDRESS` | **yes** | – | Host address for the site's ports. `127.0.0.1` = this machine only; `0.0.0.0` = public. No default: exposing the site is a decision. |
| `NEXUS_TLS_DIR` | **yes** | – | Absolute host path of the certificate directory. |
| `NEXUS_WEB_HTTPS_PORT` / `NEXUS_WEB_HTTP_PORT` | no | `443` / `80` | Host ports. |
| `NEXUS_WEB_TRUSTED_PROXIES` | `proxy` mode | – | Comma-separated addresses or CIDR ranges allowed to state the client address. Never `0.0.0.0/0`. |
| `NEXUS_WEB_HSTS_MAX_AGE` | no | `31536000` | Seconds; `0` turns HSTS off. |
| `NEXUS_PROD_SIGNUP_ENABLED` | no | `false` | Self-signup. |
| `NEXUS_EDGE_SUBNET` / `NEXUS_EDGE_WEB_IP` | no | `172.31.250.0/29` / `172.31.250.2` | The `web`–api network and `web`'s address on it (the only proxy the API trusts). Change both together if the range is taken. |
| `NEXUS_S3_BUCKET`, `NEXUS_WORKER_CONCURRENCY`, `NEXUS_CONTAINER_LOG_LEVEL` | no | `nexus`, `4`, `INFO` | |

Secrets (`.env`) and application settings are in [configuration.md](configuration.md). The
production file fixes `NEXUS_ENV=production` and `NEXUS_AUTH_COOKIE_SECURE=true`; they can't be
relaxed through a variable.

### The `web` container (set by the Compose file)

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `NEXUS_WEB_TLS_MODE` | **yes** | – | `terminate`, `proxy` or `off`. |
| `NEXUS_WEB_SERVER_NAME` | **yes** | – | One host name, no scheme, port or wildcard. |
| `NEXUS_WEB_API_UPSTREAM` | no | `api:8000` | `host:port` of the API. Re-resolved every 10 s. |
| `NEXUS_WEB_TLS_CERT` / `NEXUS_WEB_TLS_KEY` | no | `/run/nexus/tls/tls.crt` / `tls.key` | `terminate` mode. |
| `NEXUS_WEB_PUBLIC_HTTPS_PORT` | no | `443` | Port used in the HTTP→HTTPS redirect. |
| `NEXUS_WEB_TRUSTED_PROXIES` | `proxy` mode | – | See above. Refused in the other modes. |
| `NEXUS_WEB_HSTS_MAX_AGE` | no | `31536000` (`terminate`, `proxy`) | Refused in `off` mode unless `0`. |
| `NEXUS_WEB_MAX_UPLOAD_BYTES` | no | `10485760` | Largest document upload. The backend's own limit is 10 MiB and is not configurable, so raising this changes nothing; lowering it does. |
| `NEXUS_WEB_API_READ_TIMEOUT_SECONDS` | no | `660` | Must exceed the longest model deadline (the API allows up to 600 s per route), so a slow answer ends with the API's own 504. |
| `NEXUS_WEB_RESOLVER` | no | from `/etc/resolv.conf` | DNS server for the API's name. |

**Startup validation.** `web` refuses to start, with exit code 64 and a message naming the
variable, when a required setting is missing, a value is malformed, a certificate isn't
readable, HSTS is requested without TLS, or the rendered configuration fails `nginx -t`.
The backend validates its own settings the same way and never echoes secret values.

**Nothing is configured at build time.** The app is same-origin only: the build takes no API
URL, key or other variable, so no secret can end up in the JavaScript and nothing points at
`localhost`. `npm run size` (part of the image build) fails if a built file names a local host.

## Operations

### Logs

All containers log JSON to stdout with rotation (10 MB × 5 files each). Ship them from Docker.

- **`web` access log**, one object per request: `timestamp`, `request_id`, `method`, `path`,
  `status`, `bytes_sent`, `duration_s`, `upstream_duration_s`, `cache` (only for `/readyz`),
  `client_ip`, `user_agent`.
- **Deliberately not logged by `web`:** query strings (an invitation link carries its token
  there), `Referer`, cookies, `Authorization`, request and response bodies.
- **Request correlation.** `web` sends `X-Request-ID` to the API (a well-formed value from the
  caller is kept, otherwise a random one), the API logs it and returns it, and the app shows it
  in error messages. Search both logs for one id to follow a request.
- nginx's **error log** is plain text and, for requests nginx itself rejects, includes the
  request line with its query string. Treat it as sensitive.
- A scan of the logs of `web`, `api` and both workers after the full end-to-end journey found
  no password, token, API key, cookie value or document text (G2.19 test stack).

### Shutdown and restart

- `docker compose ... stop` (or `down`, which also removes the containers but **keeps volumes**).
- `web` gets SIGQUIT: it stops accepting connections and lets in-flight requests finish, for up
  to 25 s (measured idle stop: about 1 s, exit code 0).
- The API drains for up to 20 s; workers finish or re-queue their task (60 s); PostgreSQL and
  RabbitMQ get 60 s to shut down cleanly.
- Every long-running service restarts unless stopped by you (`restart: unless-stopped`).
- **Never run `down -v`** on a production stack: it deletes the data volumes.

### Upgrades

1. Back up (below).
2. Build or pull the new images and set `NEXUS_IMAGE_TAG`.
3. `up -d --wait`: the `migrate` job runs before the API and workers start.
4. `python scripts/verify_web.py ...`.

Users with the app open keep working. If a release replaced a code chunk their tab hasn't
loaded yet, the app shows "Reload to continue" when they navigate there.

### Resources

Measured on the workstation after the end-to-end journey with a 10 MiB upload and the
`llama3.2:3b` model loaded (`docker stats`, one sample; not a load test, not the laptop):

| Service | Memory used | Limit |
|---|---|---|
| web | 21–26 MiB | 128 MiB |
| api | 168 MiB | 512 MiB |
| worker | 353 MiB | 1 GiB |
| ingest-worker | 495 MiB | 768 MiB |
| agent-worker (Phase 5) | not measured | 768 MiB |
| agent-resume-worker (Milestone 2.1) | see docs/reports/milestone-2.1 | 768 MiB |
| beat | 143 MiB | 256 MiB |
| qdrant | 473 MiB | 1 GiB |
| postgres | 57 MiB | 1 GiB |
| rabbitmq | 129 MiB | 512 MiB |
| seaweedfs | 186 MiB | 512 MiB |
| redis | 9 MiB | 320 MiB |
| ollama (optional) | 3.0 GiB | 6 GiB |

The `nexus-web` image is 20 MB. The ingest worker was at 64 % of its limit while embedding the
largest allowed document; watch it if you ingest many large files.

**Large documents are slow, and they hold up the queue.** Ingestion runs one document at a
time, with embeddings computed on the CPU. A 10 MiB text file was still being embedded after
more than 6 minutes on the workstation (all cores busy), and two small documents uploaded
meanwhile stayed "Queued" behind it. Its total time was not measured: the test stack was
reset first. Plan for this before inviting people to upload large files.

## Backup and restore

| Volume | Holds | If lost |
|---|---|---|
| `pgdata` | Everything of record: users, workspaces, documents' text and metadata, audit log | **Unrecoverable without a backup.** |
| `seaweedfs` | The uploaded original files | Documents can't be re-indexed or downloaded. Back up together with `pgdata`. |
| `qdrant_storage` | Search vectors | Rebuildable: re-index the documents. |
| `qdrant_snapshots` | Qdrant's own snapshots | Optional. |
| `rabbitmq` | Queued tasks | Tasks in flight are lost; ingestion can be retried from the app. |
| `embedding_models` | The downloaded embedding model | Run the pull job again. |
| (none) Redis | Rate-limit counters, task results | Nothing durable. |

Also back up, outside the volumes: `.env` (secrets and the signing key), `prod.env`, the
certificate directory, and your models file.

- **How.** The procedures for PostgreSQL (`pg_dump` with a backup role), object storage and
  Qdrant snapshots are in [operations.md](operations.md), "Backup and recovery". They apply
  unchanged; run the commands with `docker compose -f deploy/compose/docker-compose.prod.yml ...
  exec`.
- **Consistency.** Take the PostgreSQL dump first, then the files: a file without a database
  row is harmless, a row without its file is not.
- **Restore** into a stopped stack: restore `pgdata` and `seaweedfs`, start the stack, then
  re-index if you didn't restore `qdrant_storage`.
- **Milestone 4.1:**
  - `deploy/backup/nexus_backup.py` takes verified dumps and prunes them after 30 days (the
    approved policy). Schedule it with the host's scheduler.
  - A restore must replay the deletion ledger (`nexus retention replay`) **before** the API
    serves traffic, and must keep object ownership: [deploy/backup/README.md](../deploy/backup/README.md).
  - The dump, restore and replay path is tested on disposable databases. No pilot backup was
    taken or restored.
- **Migration 0029 (Milestone 5):** re-run `deploy/postgres/bootstrap.sql` (it adds the NOLOGIN
  role `nexus_dispatch`, which owns the task-recovery and schedule functions) before migrating
  past 0028; the migration refuses to run without it. On an existing Compose database:
  `docker compose … exec postgres /docker-entrypoint-initdb.d/10-nexus-bootstrap.sh`, then
  `docker compose … run --rm --build migrate`. A fresh installation runs the script on first
  start. Nothing else changes in Compose: beat now publishes only the scheduler tick, and the
  general worker runs the tick and the reconciler.
- **Retention-worker (Milestone 4.1):** set `NEXUS_DB_PURGE_PASSWORD` in `.env`
  (`scripts/generate_env.py --add-missing`), re-run the bootstrap script on an existing database,
  then migrate. Compose refuses to start without the password.
- **Deletion ledger (Milestone 4.1 final follow-up):** provision a **separate S3-compatible
  service** (another provider, account or region) with a bucket and an identity limited to it, and
  set `NEXUS_RETENTION_LEDGER_ENDPOINT_URL` (https), `NEXUS_RETENTION_LEDGER_BUCKET`,
  `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID` and `NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY` in `.env`.
  `docker-compose.prod.yml` refuses to start without them, and the retention-worker refuses an
  endpoint equal to the document storage's. See [deploy/backup/README.md](../deploy/backup/README.md).

## Troubleshooting

| Symptom | Likely cause | Check |
|---|---|---|
| `web` exits at once with code 64 | A setting is missing or malformed | `docker compose ... logs web`: the line names the variable. |
| Compose stops with "required variable ... is missing" | `.env` or `prod.env` lacks it | The message names it. |
| Browser: connection reset on HTTPS | The host name differs from `NEXUS_PUBLIC_HOST` (by IP address, for example) | Use the configured name. |
| `421` on plain HTTP | Same: unknown host name | |
| Sign-in fails with 403 on refresh, or every reload signs out | `NEXUS_PUBLIC_ORIGIN` doesn't match the address bar exactly (scheme, host, port) | Compare them. |
| API calls answer `502` with "The Nexus API is not reachable" | The API is down or still starting | `docker compose ... ps api`, then its logs. |
| The api container restarts in a loop | A production rule failed at startup | Its log names the variable (cookie security, origins, Qdrant URL, fake providers). |
| `/readyz` reports Qdrant unhealthy | Certificate problem: wrong name (must be `qdrant`), not signed by `ca.crt`, expired, or unreadable by uid 1000 | `docker compose ... logs qdrant`. |
| Uploads fail with "Too large" below 10 MiB | `NEXUS_WEB_MAX_UPLOAD_BYTES` was lowered, or a proxy in front has its own limit | |
| Long answers end with 504 after about a minute | A proxy in front of `web` has a shorter timeout than the model's deadline | Raise that proxy's read timeout. |
| Everyone shares one login rate limit; the audit log shows one IP | The API doesn't trust `web`: `NEXUS_EDGE_WEB_IP` changed without `FORWARDED_ALLOW_IPS`, or (in `proxy` mode) `NEXUS_WEB_TRUSTED_PROXIES` is wrong | The `client_ip` in `web`'s access log should be the real client. On Docker Desktop it is always the Docker gateway. |
| The app shows "Some Nexus services are unavailable" | `/readyz` failed: a dependency is down, or a proxy in front doesn't forward `/readyz` to `web` | Open `https://<host>/readyz`: it must be JSON from the API, not the app's HTML. |
| "Reload to continue" in the app | A code chunk failed to download (offline, or a release replaced it) | Reload. If it persists, check that `/assets/` files of the current build are served. |
| Blank page after a custom build | A chunk cycle or blocked resource | `npm run size` in `frontend/`, and the browser console for CSP messages. |
| "network ... Pool overlaps" at `up` | The edge subnet is in use | Set `NEXUS_EDGE_SUBNET` and `NEXUS_EDGE_WEB_IP` to a free range. |

## Local production-like run

For trying the production stack on your own machine (what G2.19 tested):

```bash
uv run --project backend python scripts/generate_local_tls.py --out /abs/path/outside/the/repo/tls
cp deploy/compose/prod.env.example deploy/compose/prod.env
# In prod.env: NEXUS_IMAGE_TAG=local  NEXUS_PUBLIC_HOST=localhost
#              NEXUS_PUBLIC_ORIGIN=https://localhost:8443  NEXUS_WEB_HTTPS_PORT=8443
#              NEXUS_WEB_HTTP_PORT=8088  NEXUS_WEB_BIND_ADDRESS=127.0.0.1  NEXUS_TLS_DIR=<that path>
docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env \
  up -d --build --wait
python scripts/verify_web.py https://localhost:8443 --cafile <that path>/ca.crt --http-port 8088
```

Open `https://localhost:8443` (the browser warns about the private CA unless you import
`ca.crt`). Use the name `localhost`, not `127.0.0.1`: other host names are refused.

## Not covered by this milestone

- Public DNS, public certificates and their renewal, firewalls, a CDN.
- High availability, more than one host, managed databases.
- Load and soak testing; alerting; metrics dashboards.
- Scheduled backups: the tool and its 30-day pruning exist (Milestone 4.1), but no scheduler
  entry is installed for you, and no restore drill of a production database has been done.
- Image vulnerability scanning of `nexus-web` in CI.
- Validation on the 8 GB laptop and in browsers other than Edge.
- Strong prompt-injection detection. Rule-based screening caught 7 % of independently written
  injections (G3.5 follow-up); treat document content as untrusted whatever its screening result
  ([rag-trust.md](rag-trust.md)). The shadow judge stays off (`NEXUS_JUDGE_MODEL_ALIAS` unset)
  until it is validated with a real local model.
