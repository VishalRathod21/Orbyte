# AMD64 deployment runbook: the public-demo profile

How to install, check, back up, upgrade, roll back and shut down **Orbyte** on **one AMD64
(x86-64) Linux host** with Docker Compose, using the **public-demo profile** (the local model
`llama3.2:3b` only). Written for the person who will operate that host.

The product is called Orbyte. Commands, settings and image names keep the earlier `nexus` name on
purpose (`nexus-backend`, `NEXUS_*`, the `nexus` command): they are identifiers, not branding.

This runbook only uses files and commands that ship in this repository. Background and the
reasons behind each setting are in [deployment.md](deployment.md), [operations.md](operations.md)
and [deploy/backup/README.md](../deploy/backup/README.md).

## Read this first: what has and has not been tried

**No public host exists yet. Nothing in this runbook has been run on one.** Every step below
carries one of these marks:

| Mark | Meaning |
|---|---|
| **Rehearsed** | Run on the workstation (Windows, Docker Desktop, WSL2) with the release images, on a disposable stack bound to `127.0.0.1`, with certificates from a private test CA. The report section with the evidence is named. |
| **Rehearsed earlier** | Run on a disposable stack in an earlier milestone, not repeated with the release images. |
| **Not rehearsed** | Written from the shipped files and documentation. Never run. Expect to adjust it. |

Report sections such as "15.16" are in `docs/reports/milestone-7/README.md`; "M7.3" means
`docs/reports/milestone-7-3/README.md`. Those folders are not part of the source archive; they
stay on the workstation.

Never rehearsed anywhere: a Linux host, a firewall, a public certificate and its renewal, the
systemd backup timer, a copy of a backup on another machine, an independent ledger store, an
outside availability probe, and real visitors.

## 1. What you need

### 1.1 The host

| Need | Value | Basis |
|---|---|---|
| CPU architecture | AMD64 (x86-64) | The release images are `linux/amd64`. ARM64 is unverified. |
| CPU | 2 cores for the stack | **Rehearsed** on 2 logical CPUs of a larger workstation (15.10, 15.11). A real 2-core host will be slower than those cores. |
| Memory | 12 GB | The stack peaked at **5,467 MiB** with two users at once (15.11). The acceptance limit is 10 GiB. The host's own needs come on top. |
| Disk | 40 GB or more | Images about 7 GB (the model server image alone is 5.1 GB); the model 2.0 GB; the embedding model about 64 MB; then your documents, the database, logs and 30 days of backups. Not measured on a real host. |
| System | A current 64-bit Linux with Docker Engine and the Compose plug-in (`docker compose`), and `python3` | **Not rehearsed.** The rehearsals used Docker Desktop with Compose 2.23. |
| Ports | 443 and 80 open to visitors; 22 for you | **Not rehearsed.** No other port is published by the stack. |
| A host name | One DNS name pointing at the host | **Not rehearsed.** |
| A certificate | For that name, from a public certificate authority | **Not rehearsed.** |
| A separate S3-compatible storage account | For the deletion ledger (section 6). **Required**: the stack refuses to start without it. | **Not rehearsed** with a real provider. |
| Somewhere off the host | For backup copies and for a copy of the secrets | **Not rehearsed.** |

### 1.2 What the public-demo profile is

- **Files:** `docker-compose.prod.yml` + `ollama.override.yml` + `public-demo.override.yml`.
- **Model:** `llama3.2:3b` only, on the host's CPUs. No outside model provider, no key.
- **CPU:** every container is pinned to the same two CPUs (`NEXUS_CPUSET`, default `0,1`).
- **Limits of this profile** are in section 12. Read them before inviting anyone.

### 1.3 The release images

| Image | Tag | Image ID |
|---|---|---|
| Backend | `nexus-backend:m7-rc1-f7` | `sha256:16c71a9520d59e6f62abf2486ca9242042f6ee00877f9f85444f41397a331fce` |
| Web (Orbyte branding) | `nexus-web:orbyte-m73` | `sha256:85922fa8cefcee4cbc2ab448f8adafcc37a460751542318ab11b70f03c298f34` |
| Web (earlier name, RC1 as accepted) | `nexus-web:m7-rc1-a6` | `sha256:c9a51d814f9db9f683327ca640eafce1d7b5c42505c72215a6f657922f86b4d3` |

The backend image is the one RC1 was accepted with. Everything marked **Rehearsed** was run with
it and with the `m7-rc1-a6` web image. The `orbyte-m73` web image differs in the visible name, the
mark and the recording only (same nginx configuration); it was verified separately (M7.3: the
outside check and all 12 browser tests). Use `orbyte-m73` for a new installation.

## 2. Get the software onto the host

### 2.1 The source archive (workstation)

Only the first milestone is committed to Git, so `git clone` would deploy the wrong code. Make
an archive of the working tree. **Rehearsed** (15.16, Phase 2: 1,130 entries, no `.env`, no
caches, no secrets found):

```bash
# workstation, repository root. On Windows (Git Bash) add --force-local if the output path
# contains a drive letter.
tar --exclude=.env --exclude=.git --exclude=node_modules --exclude=.venv --exclude=__pycache__ \
    --exclude='*.py[cod]' --exclude=.pytest_cache --exclude=.ruff_cache --exclude=.mypy_cache \
    --exclude=.import_linter_cache --exclude=.coverage --exclude=coverage.xml --exclude=htmlcov \
    --exclude='*.egg-info' --exclude=frontend/dist --exclude=frontend/test-results \
    --exclude=frontend/playwright-report --exclude='./~' \
    --exclude=docs/reports --exclude=unslop-backup --exclude='*.dump' \
    -czf ../nexus-m7.tgz .
sha256sum ../nexus-m7.tgz
```

The archive never contains `.env`. The workstation's `.env` is not used on the host.

### 2.2 The images: two ways

**Way A, recommended: carry the tested images.** The host then runs exactly the bytes that were
tested.

```bash
# workstation
docker save nexus-backend:m7-rc1-f7 nexus-web:orbyte-m73 | gzip > ../nexus-images-rc1.tgz
sha256sum ../nexus-images-rc1.tgz

# host, after copying both files (scp, by your own means)
sha256sum ~/nexus-m7.tgz ~/nexus-images-rc1.tgz       # must equal the workstation's values
mkdir ~/nexus && tar -xzf ~/nexus-m7.tgz -C ~/nexus && cd ~/nexus
gunzip -c ~/nexus-images-rc1.tgz | docker load
docker image inspect -f '{{.Id}}' nexus-backend:m7-rc1-f7 nexus-web:orbyte-m73   # must equal section 1.3
# The Compose file uses ONE tag for both images. Give the tested pair one new tag:
docker tag nexus-backend:m7-rc1-f7 nexus-backend:rc1
docker tag nexus-web:orbyte-m73    nexus-web:rc1
```

Status: `docker save` of the RC1 pair is **rehearsed** (15.15, the secret scan saved them). The
copy, `docker load` on another machine and the `docker tag` step are **not rehearsed**. The
rehearsals named the web image through a test-only override instead of a shared tag.

**Way B: build on the host from the archive.** `docker compose ... build` with the unmodified
Dockerfiles. It downloads base images and packages, and it produces **new images with different
IDs**: the tests then describe the source, not the bytes you run. The build itself is
**rehearsed** on the workstation (15.3, 15.10, 15.14); a build on the host is **not**.

Use `--pull never --no-build` on `up` when you use Way A, so Compose can neither build nor
download a different image by accident.

## 3. Configure (no secret ever leaves the host)

### 3.1 Secrets: `.env`

Generate them **on the host**. **Not rehearsed** on a host; the generator itself is used by every
rehearsal stack.

```bash
cd ~/nexus
# needs Python with the backend's packages; the plan uses the uv image for that (a download):
docker run --rm -v "$PWD":/src -w /src ghcr.io/astral-sh/uv:python3.12-bookworm-slim \
    uv run --project backend python scripts/generate_env.py
chmod 600 .env
```

- Every secret is required; Compose stops and names the variable when one is missing. There are
  no default passwords.
- Never commit `.env`, never paste it into a chat, a ticket or a log.
- Put a copy in your password manager. Losing the database passwords locks you out of your own
  data; losing the signing key signs everyone out.
- Then add the four ledger values by hand (section 6).

### 3.2 Settings: `prod.env`

```bash
cp deploy/compose/prod.env.example deploy/compose/prod.env
```

Set, in `deploy/compose/prod.env` (no secrets belong in this file):

| Variable | Value for the public demo | Note |
|---|---|---|
| `NEXUS_IMAGE_TAG` | `rc1` (Way A) | One tag for both images. |
| `NEXUS_PUBLIC_HOST` | your host name | Other host names are refused. |
| `NEXUS_PUBLIC_ORIGIN` | `https://<your host name>` | Must match the address bar exactly. |
| `NEXUS_WEB_TLS_MODE` | `terminate` | The web container holds the certificate. |
| `NEXUS_WEB_BIND_ADDRESS` | `127.0.0.1` first, `0.0.0.0` when you go public | No default: exposing the site is a decision. |
| `NEXUS_TLS_DIR` | absolute path, for example `/etc/nexus/tls` | Section 5. |
| `NEXUS_WEB_HSTS_MAX_AGE` | `300` at first | Raise it to `31536000` once HTTPS is known to work. |
| `NEXUS_CPUSET` | `0,1` | The two CPUs every container shares. On a larger host choose two that are not hyperthread siblings. |
| `NEXUS_OLLAMA_NUM_THREAD` | `2` | **Must equal the number of CPUs in `NEXUS_CPUSET`.** With more threads than CPUs every model call timed out (finding F-7, 15.9). |
| `NEXUS_WORKER_CONCURRENCY` | `2` | The value used in every rehearsal on 2 CPUs. The file's default is 4. |
| `NEXUS_EMBEDDING_THREADS` | `2` | As above. The default is 4. |
| `NEXUS_PROD_SIGNUP_ENABLED` | leave unset (`false`) | Opened once in section 4.5, then closed. |

Do not set `NEXUS_OLLAMA_MEM_LIMIT`: the shipped default (6 GiB) is what was measured.

### 3.3 The command prefix

Every command below starts with the same prefix. Define it once per shell, in `~/nexus`:

```bash
C="docker compose -f deploy/compose/docker-compose.prod.yml -f deploy/compose/ollama.override.yml \
   -f deploy/compose/public-demo.override.yml --env-file .env --env-file deploy/compose/prod.env --profile app"
```

**Rehearsed** with these three files and two env files (15.10 to 15.16); the rehearsals added one
test-only override for subnets, test certificates and a local stand-in for the ledger store.

## 4. First start

### 4.1 Models (two downloads, once)

Both jobs need the network. **Not rehearsed in M7.2**: the rehearsal stacks mounted existing,
verified model volumes.

```bash
$C --profile models run --rm embedding-model-pull
$C --profile llm-models run --rm ollama-model-pull     # llama3.2:3b, about 2.0 GB, digest checked
```

### 4.2 Start: database first, then migration, then the application

```bash
$C up -d --wait --pull never --no-build      # Way A. With Way B: $C up -d --wait
$C ps
```

**Rehearsed** (15.16 Phase 4 and every earlier M7.2 run; about one minute to healthy, with the
model volumes already filled).

- **Database initialisation** happens by itself on the first start of an empty `pgdata` volume:
  PostgreSQL runs the bootstrap script (roles and extensions).
- **Migration** runs as the one-off `migrate` job before the API and workers start. It must end
  with exit code 0 and the database at revision **0029**:
  ```bash
  $C exec -T postgres psql -U postgres -d nexus -Atc "select version_num from alembic_version"
  ```
- **Workers** start after the migration: `worker`, `ingest-worker`, `agent-worker`,
  `agent-resume-worker`, `retention-worker` and one `beat`. Run exactly one `beat`.

### 4.3 Health checks

| Check | Command | Healthy means |
|---|---|---|
| Containers | `$C ps` | Every long-running service `running (healthy)`; `beat` running (it has no health check); `migrate` and `seaweedfs-init` exited 0 |
| Web server only | `curl -fsS https://<host>/_web/healthz` | nginx runs. It says nothing about the API. |
| Dependencies | `curl -fsS https://<host>/readyz` | Database, Redis, broker and Qdrant answered. The web server shares one answer for 5 s. |
| Dependencies, direct | `$C exec api python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=10).read().decode())"` | The same, without the 5-second sharing |
| Restarts and out-of-memory kills | `docker inspect -f '{{.Name}} {{.RestartCount}} {{.State.OOMKilled}}' $($C ps -aq)` | `0 false` for every container |

**Rehearsed** (15.16 Phase 4). `/readyz` does not cover the model server or object storage.

### 4.4 The outside check

```bash
python3 scripts/verify_web.py https://<host> --http-port 80
```

**Rehearsed** against `https://localhost:9443` with the private test CA (`--cafile`), 15.16
Phase 4: 121 of 121 checks on the release image pair. **Not rehearsed** from outside against a public certificate: that is acceptance
criterion A2.

### 4.5 The first owner, then close sign-up

1. Set `NEXUS_PROD_SIGNUP_ENABLED=true` in `prod.env`, then `$C up -d --wait api`.
2. Sign up in the browser. That account owns the first workspace.
3. Set it back to `false` (or remove the line), then `$C up -d --wait api`.
4. Confirm sign-up is refused: `POST /v1/auth/signup` must answer **404**.

**Rehearsed** (15.15 and 15.16 Phase 1): with sign-up off the request answers 404 and creates
nothing; the 31st login within a minute from one address answers **429** with `Retry-After`.
After this, people join by invitation (Settings → Members). Orbyte sends no e-mail: you pass on
the link.

## 5. HTTPS and host names

`NEXUS_TLS_DIR` holds:

| File | For | Readable by |
|---|---|---|
| `web/tls.crt`, `web/tls.key` | the site: certificate with its chain, and its key | uid 101 |
| `ca.crt` | the CA that signed the Qdrant certificate | api and workers |
| `qdrant/tls.crt`, `qdrant/tls.key` | the internal name `qdrant`, signed by `ca.crt` | uid 1000 |

- **Internal certificates** (`ca.crt`, `qdrant/`): `scripts/generate_local_tls.py --out <dir>`
  makes a private CA and the Qdrant certificate. **Rehearsed** (every M7.2 stack).
- **The site certificate** must come from a public certificate authority for your host name.
  **Not rehearsed.** Until you have one, keep `NEXUS_WEB_BIND_ADDRESS=127.0.0.1` and reach the
  site through an SSH tunnel with the test certificate.
- **Renewal:** replace the files, then `$C restart web`. Nothing reloads certificates by
  itself. **Not rehearsed.**
- **Host name checks the software makes** (**rehearsed**, 15.8 and 15.10, finding F-6):
  - the web server refuses requests for any other host name;
  - the backend verifies the certificate **and the host name** of the ledger store and of the
    document store. A certificate for the wrong name, or from an untrusted CA, is refused and
    nothing is deleted.
- **Check from outside** (**not rehearsed** on a public host):
  ```bash
  openssl s_client -connect <host>:443 -servername <host> -verify_return_error </dev/null | head -20
  curl -sI http://<host>/            # must answer 308 to https://<host>/
  ```

## 6. The deletion ledger

Purges write their intent to a **separate** S3-compatible store before they delete anything. With
the ledger unreachable, nothing is purged.

1. Create a bucket at a storage service that is **not** this host: another provider, another
   account, or at least another region. A second bucket on the same server is not independent,
   and the software cannot detect that. It is your responsibility.
2. Create an access key that can use **only** that bucket.
3. Add to `.env` (secrets, so not `prod.env`):
   `NEXUS_RETENTION_LEDGER_ENDPOINT_URL` (must be `https`), `NEXUS_RETENTION_LEDGER_BUCKET`,
   `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID`, `NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY`, and
   `NEXUS_RETENTION_LEDGER_REGION` if the provider needs one.
4. Start (section 4.2) and check:
   ```bash
   $C ps retention-worker                                  # running (healthy)
   $C run --rm --no-deps retention-worker retention status         # counts per workspace, changes nothing
   $C run --rm --no-deps retention-worker retention flush-ledger   # writes queued events now
   ```

Status:
- The refusals are **rehearsed** (15.7 to 15.10): no ledger settings, a plain `http` endpoint, an
  endpoint equal to the document store, a wrong host name, an untrusted CA and a stopped ledger
  all fail safe, and a purge deletes nothing.
- The two operator commands are **rehearsed** against a local HTTPS stand-in (15.16 Phase 4).
- That stand-in ran on the same machine, so it is a **protocol rehearsal only**. A real,
  independent ledger store is **not rehearsed** (acceptance criterion A7).
- Never restore the ledger bucket from an older snapshot, and never roll it back.

## 7. Backups and restore

### 7.1 Take and verify a backup

```bash
B="docker compose -f deploy/compose/docker-compose.prod.yml --env-file .env --env-file deploy/compose/prod.env"
sudo install -d -m 0700 /var/backups/nexus
python3 deploy/backup/nexus_backup.py create --dir /var/backups/nexus -- $B
python3 deploy/backup/nexus_backup.py verify /var/backups/nexus/nexus-<time>.dump -- $B
python3 deploy/backup/nexus_backup.py prune --dir /var/backups/nexus --dry-run
```

- `create` dumps the database, writes a checksum and a manifest, and verifies the dump. A dump
  that fails verification is deleted, never kept.
- `prune` deletes sets older than 30 days, but never the newest verified one.
- The tool only needs the `postgres` service, so the short prefix `$B` is enough. It works while
  the application runs.
- **Rehearsed** with the release images (15.15 and 15.16 Phase 1): create, verify, a damaged copy
  rejected, prune dry run. And once more with the stack running (15.16 Phase 4).

### 7.2 Schedule it

```bash
sudo deploy/backup/install-schedule.sh /var/backups/nexus            # systemd timer, daily 02:00
sudo deploy/backup/install-schedule.sh /var/backups/nexus cron       # or /etc/cron.d
```

**Not rehearsed**: the timer has never been installed on a Linux host. (An earlier milestone ran
the same two commands from the Windows Task Scheduler.)

### 7.3 What else to copy, and where

| What | How | Status |
|---|---|---|
| The database dump | section 7.1 | **Rehearsed** |
| A copy of each dump on another machine, encrypted | your own tool and storage; keep 30 days there too | **Not rehearsed. No backup has ever left the workstation.** |
| Uploaded files (volume `seaweedfs`) | a volume snapshot **after** the database dump, with the application stopped | **Rehearsed earlier** (Milestone 4.1 drill), not with the release images |
| Search vectors (Qdrant) | optional: they can be rebuilt by re-indexing | – |
| `.env`, `prod.env`, the certificate directory | password manager or an encrypted file off the host | **Not rehearsed** |
| The ledger bucket | on its own schedule, at its own provider | **Not rehearsed** |

Order matters: database first, then files. A file without a database row is harmless; a row
without its file is not.

### 7.4 Restore drill into a scratch database (do this before going public)

This proves a backup can be read back without touching the live database. **Rehearsed** with the
release images (15.15 and 15.16 Phase 1): revision 0029, identical structure, all 49 tables
identical to the source.

The rehearsal used a second, empty PostgreSQL container of the same image on its own new volume,
defined in a test-only override. On a host, the equivalent by hand (**not rehearsed in this
form**):

```bash
docker volume create nexus_restore_scratch
docker run -d --name nexus-restore-scratch --network none \
  -e POSTGRES_PASSWORD=<a throw-away password> -e POSTGRES_DB=nexus \
  -v nexus_restore_scratch:/var/lib/postgresql/data pgvector/pgvector:0.8.0-pg16
# create the roles the dump refers to, as deploy/postgres/bootstrap.sql does, then:
docker exec -i nexus-restore-scratch pg_restore -U postgres -d nexus --exit-on-error < /var/backups/nexus/nexus-<time>.dump
docker exec nexus-restore-scratch psql -U postgres -d nexus -Atc "select version_num from alembic_version"
```

The roles step is the part that differs from the rehearsal, where the Compose service ran the
project's own bootstrap script. Try it before you rely on it.

### 7.5 Real restore (after data loss)

Application traffic stays off until the last step. From `deploy/backup/README.md`:

```bash
$C stop web api worker ingest-worker agent-worker agent-resume-worker retention-worker beat
$C exec -T postgres sh /docker-entrypoint-initdb.d/10-nexus-bootstrap.sh
$C exec -T postgres pg_restore -U postgres -d nexus --exit-on-error < /var/backups/nexus/nexus-<time>.dump
$C run --rm migrate
# restore the uploaded files from the matching snapshot; LEAVE THE LEDGER BUCKET AS IT IS
$C run --rm retention-worker retention replay --since <backup time, ISO 8601>
# act on any "operator_actions" in the output, then:
$C up -d --wait
```

- Restore as the superuser and keep ownership (no `--no-owner`).
- The replay deletes again whatever was deleted after the backup, and ends every session.
- `pg_restore` needs an **empty** database: this procedure is for a new or emptied `pgdata`
  volume, not for restoring over live data.
- Status: **rehearsed** on the release images (M7.3, Phase 6) on a disposable stack: the
  database was dropped, restored from a backup that predated a document deletion and a key
  revocation, and replayed with the application stopped; afterwards the document was deleted
  again, and the revoked key and the old session were refused. That drill did not restore the
  uploaded files from a snapshot or include a purge (Milestone 4.1 did, on earlier images).
  Never done on production data.

## 8. Monitoring and alerting

What ships and works:

| Need | What to use | Status |
|---|---|---|
| Is each service alive | Compose health checks; `restart: unless-stopped` restarts a crashed service | **Rehearsed** |
| Is the site usable | `https://<host>/readyz` (section 4.3) | **Rehearsed** locally |
| Logs | JSON on stdout, rotated by Docker (10 MB × 5 per container). `$C logs --since 1h api` | **Rehearsed** |
| Follow one request | the `X-Request-ID` shown in the app's error message appears in the `web` and `api` logs | **Rehearsed earlier** |
| Memory and CPU | `docker stats --no-stream` | **Rehearsed** |
| Queues | `$C exec rabbitmq rabbitmqctl -q list_queues name messages consumers` | **Rehearsed** |
| Stuck work | `task_recovery` rows and `task.recovery_republished` audit entries: the reconciler re-sends a lost message by itself (section 9) | **Rehearsed** (15.15, 15.16) |
| Scheduler | `$C exec -T worker nexus schedule status` (jobs, active runs, recent outcomes; changes nothing) | **Rehearsed** (15.16 Phase 4) |

**The operational check** (M7.3). `deploy/ops/nexus_ops_check.py` does the daily look below in
one command and exits 0 (nothing found), 1 (warnings) or 2 (critical), so cron or a systemd
timer can alert on it. It only reads; it restarts nothing.

```bash
python3 deploy/ops/nexus_ops_check.py --backup-dir /var/backups/nexus -- $C
```

It reports: a service not running or unhealthy, a failed one-off job, a container killed for
memory or restarted, a container at 85 % (warning) or 95 % (critical) of its memory limit, a
queue without a consumer or with a backlog, dead-lettered messages, readiness not green, no
verified backup in the last 26 hours, and low disk space. **Rehearsed** (M7.3): exit 0 on the
healthy stack; exit 2 naming the stopped worker and its queue; exit 0 again after the restart.
Scheduling it on a host, and sending its output somewhere you will see it, is **not
rehearsed**.

What does **not** ship ready to use:

- **An outside probe.** Nothing watches the site from outside. Set up a monitor on
  `https://<host>/readyz` at a third party, and test it once by stopping `web`
  (acceptance criterion A11). **Not rehearsed.**
- **Metrics.** The API has `/metrics`, but the production Compose file passes no
  `NEXUS_METRICS_TOKEN`, so in production it answers 404. `deploy/observability/` holds example
  Prometheus rules and a Grafana dashboard that **have never been run**.
- **Alerts.** Nothing delivers one to you. The operational check gives a scheduler an exit
  code; where the message goes (mail, a chat hook) is yours to set up.

Daily look (a few minutes):

```bash
$C ps                                                        # anything not healthy?
docker inspect -f '{{.Name}} {{.RestartCount}} {{.State.OOMKilled}}' $($C ps -aq)
docker stats --no-stream                                     # api near its 512 MiB? ollama near 6 GiB?
$C exec rabbitmq rabbitmqctl -q list_queues name messages consumers   # a queue growing? a consumer missing?
df -h /var/lib/docker /var/backups/nexus                     # disk
ls -lt /var/backups/nexus | head -4                          # did last night's backup arrive?
$C logs --since 24h retention-worker | grep -c ledger_unavailable    # must be 0
```

## 9. Incident response

| What you see | Likely cause | What to do |
|---|---|---|
| The site must come down **now** | – | `$C stop web` (under a second). Data and the other services are untouched. Back: `$C up -d --wait --no-deps web`. **Rehearsed** (15.16 Phase 4). |
| API calls answer `502` "The Orbyte API is not reachable" | the API is down or starting | `$C ps api`, `$C logs --tail 100 api`. The web server finds a restarted API by itself. |
| The api restarts in a loop | a production rule failed at start | Its log names the variable. |
| `503` with `Retry-After` | the database was briefly unavailable | Wait and retry; check `$C ps postgres`. |
| `429` on login | more than 30 logins a minute from one address | Expected. It clears within the minute. Do not raise the limit. |
| Answers time out (504 after 180 s) | model too slow | Check `NEXUS_OLLAMA_NUM_THREAD` equals the CPUs in `NEXUS_CPUSET`; `$C logs ollama`. |
| An agent run stays `queued` or `running` | its message was lost | Nothing to do: the reconciler re-sends it after 2 to 5 minutes. **Rehearsed** (15.15, 15.16): recovered in about 3 minutes, never run twice. |
| A document stays "Queued" | a large document is ahead of it; ingestion is one at a time | Wait. A lost ingestion message is recovered after about 13 minutes (Milestone 6). |
| A container was killed for memory | `OOMKilled true` | Note which. Do not raise limits without measuring; see section 12. |
| Every request stalls for several seconds, then carries on; the api logged nothing meanwhile | the api container is at its 512 MiB memory limit | `docker stats --no-stream`: if the api is near 100 %, `$C restart api`, and report it (section 12). |
| `ledger_unavailable` in the retention-worker log | the ledger store is unreachable or its certificate is wrong | Fix the store. Purges wait and delete nothing meanwhile. |
| Disk full | logs, backups or uploads | `docker system df` (read only). Remove old backup sets with `nexus_backup.py prune` only. |
| A secret may be exposed | – | Take the site down (`$C stop web`). Rotate the signing key and CSRF secret as in [operations.md](operations.md), "JWT signing keys"; revoke sessions per workspace (`nexus sessions revoke-all`); replace the ledger key at its provider. **Changing database passwords is not a documented procedure**: plan it before you need it. **Not rehearsed.** |
| Data damaged or lost | – | Section 7.5. |

Never run `docker compose down -v`, `docker volume rm` or `docker system prune` on this host:
they delete data.

## 10. Upgrade and rollback

### 10.1 Upgrade

1. **Back up** (section 7.1) and note the time.
2. Load or build the new images; keep the old ones.
3. Set `NEXUS_IMAGE_TAG` to the new tag in `prod.env`.
4. `$C up -d --wait --pull never --no-build`. The `migrate` job runs first.
5. Section 4.3 health checks, then `scripts/verify_web.py`.

People with the app open keep working; a tab may show "Reload to continue".

### 10.2 Rollback

- **A release without a new migration:** set `NEXUS_IMAGE_TAG` back and
  `$C up -d --wait --pull never --no-build`. Data volumes are untouched.
- **A release with a migration:** migrations are forward-only in practice. Rollback is a
  **restore** of the backup from step 1 (section 7.5), not a downgrade.

Status: **rehearsed** on the disposable stack (15.16 Phase 4) between the release backend image
and the previous one (`m7-rc1-f6`), both at revision 0029: back, then forward, with sign-in and
the sample documents intact each time and PostgreSQL not restarted. Each direction took about
50 s, and a grounded model answer worked after the upgrade (19 s). **Not rehearsed:** an upgrade
that carries a new migration, and a rollback by restore on the release images.

## 11. Shutdown and recovery

```bash
$C stop            # graceful: web drains (25 s), api (20 s), workers finish or re-queue (60 s)
$C up -d --wait --pull never --no-build
```

- **Rehearsed** (15.10 and 15.16 Phase 4): the stop took about 26 s and every application
  service exited 0 (Qdrant ends with 143, its normal answer to the stop signal); after the
  restart (about 56 s) every service was healthy and the data intact.
- `$C down` also removes the containers and keeps the volumes. **Never add `-v`.**
- **After a host reboot** Docker starts the containers again (`restart: unless-stopped`).
  **Not rehearsed** on a real reboot.
- **After a crash** of a worker in the middle of work (**rehearsed**, 15.10):
  an ingestion is resumed without duplicate chunks; an agent run is resumed; a tool call that is
  not safe to repeat is **not** sent again, and its unknown outcome is recorded for a person to
  check.
- Redis keeps no data on disk by design. After a restart, rate-limit counters start again.

## 12. Known limits of the public-demo profile

- **No approvals on the live demo.** Tool-using agents with approval and resume need the larger
  model `qwen3:14b`, which does not fit: with it the stack reached 13,027 MiB (15.10). The demo
  has no such route and no tool servers. An agent that names `qwen` is refused. The site shows a
  **labelled, pre-recorded** demonstration made on a workstation instead (15.12 to 15.14).
- **Speed.** One model, one request at a time, on 2 CPUs. Rehearsed answers took about 8 to
  21 s on the workstation's cores (15.10); a small host will be slower, and requests queue behind
  each other. The answer deadline is 180 s.
- **Large uploads hold up the queue.** Ingestion is one document at a time on the CPU.
- **Memory** was measured for about a minute with two users (5,467 MiB). It is not a sustained
  load test.
- **Concurrency.** A 12-thread workload (retrieval, lists, uploads, foreign reads) ran for 90 s
  at a time against this profile on 2 CPUs (15.16 Phase 5): about 33 requests a second, no
  errors, the slowest request 4.0 s, retrieval about 0.8 s at the median. That is the measured
  ceiling of the rehearsal, not a capacity promise for a small host.
- **Watch the API's memory.** Its limit is 512 MiB, and it reached 416 MiB (81 %) in that
  workload. An API container that sits at its memory limit **freezes for seconds at a time**
  (15.16 Phase 5 reproduced this on an older image: 5 to 6 s with every request stalled and one
  503). The cause seen so far (password hashing holding memory) is fixed in the release image.
  If `docker stats` shows the api above about 85 % and staying there, treat it as an incident:
  restart the api (`$C restart api`) and report it. Do not raise the limit without measuring.
- **One machine.** No redundancy: any fault is downtime.
- **No e-mail, no MFA, no SSO.** Invitations are links you pass on.
- **Prompt-injection screening is weak** (rule-based, 7 % of independently written attacks
  caught). Treat every uploaded document as untrusted, and upload only public sample documents.
- **Monitoring is manual** until you add a probe and alerts (section 8).
- **ARM64** is unverified. This runbook is for AMD64 only.

## 13. Before you call it live: the open items

These acceptance criteria need the real host and cannot be closed on a workstation:

| # | Item |
|---|---|
| A2 | `verify_web.py` from outside with a publicly trusted certificate |
| A3 | Only 443 and 80 (and 22 with a key) reachable from outside |
| A5, A6 | The demo journey and the recorded approval demonstration, on the deployed site |
| A7 | The retention worker against a real, independent ledger store |
| A9 (part) | A backup copied off the machine |
| A11 | The outside probe alerts within 10 minutes of `web` being stopped |
| A13 | The provider's cost page shows no charge |
