# Orbyte public demo on one Windows workstation

Files for running the **public-demo profile** on a Windows workstation with Docker Desktop, the
only ₹0 way found to host the accepted AMD64 images (campaign report,
`docs/reports/milestone-7-3/README.md`, section 5). Everything here is **local**: it starts the
stack bound to `127.0.0.1`. Making it reachable from anywhere else is a separate step that
needs the owner's approval and is **not** done by anything in this folder.

**What has been tried.** The start script, the backup with its encrypted copy, proxy mode and the
ledger behaviour were rehearsed on the workstation against local stand-ins (campaign report,
section 14). **Not tried:** a real tunnel, a real storage provider, a registered scheduled task.

| File | Purpose |
|---|---|
| `orbyte-demo.ps1` | `config`, `start`, `status`, `check`, `backup`, `stop`. Never builds, pulls or removes anything. |
| `settings.env.example` | Non-secret settings to copy and edit. |
| `secrets.additions.example` | The two ledger keys to add to `secrets.env` by hand. Placeholders only. |
| `offsite.env.example`, `backup-store.env.example` | Where the encrypted copies go, and that bucket's keys. Placeholders only. |
| `web-image.override.yml` | Names the web image separately (the accepted pair has two tags). |
| `tasks/register-tasks.ps1` | Definitions of the two scheduled tasks. Preview unless `-Apply` is given. |
| `tailscale-serve-plan.md` | Tunnel plan. Tried on 2026-12-05: Serve and Funnel are refused until a tailnet administrator enables them. |

## 1. The folder that holds your settings: ORBYTE_HOME

Choose a folder **outside the repository**, readable by your account only, for example
`C:\ProgramData\Orbyte`. The script refuses a folder inside the repository.

| In ORBYTE_HOME | What | Secret? |
|---|---|---|
| `secrets.env` | passwords and keys of the stack | **yes** |
| `settings.env` | host name, ports, CPU set, image tags, bucket names | no (the script refuses to start if it finds a secret here) |
| `tls\` | `ca.crt`, `qdrant\tls.crt`, `qdrant\tls.key` (and `web\` in terminate mode) | the keys are |
| `backups\` | database dumps made by `backup` | **yes** (they contain everything) |
| `offsite.env` | `ENDPOINT=`, `BUCKET=`, `REGION=`, optional `CAFILE=`, `GPG=` | no |
| `backup-store.env` | `ACCESS_KEY_ID=`, `SECRET_ACCESS_KEY=` of the backup bucket | **yes** |
| `backup.pass` | the passphrase the copies are encrypted with | **yes. Keep a copy elsewhere: without it the copies are unreadable.** |
| `logs\` | output of the scheduled tasks | no |

Create it (PowerShell, repository root; nothing leaves the machine):

```powershell
$H = 'C:\ProgramData\Orbyte'
New-Item -ItemType Directory -Force $H | Out-Null
icacls $H /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null     # your account only
uv run --project backend python scripts\generate_env.py --output "$H\secrets.env"
Copy-Item deploy\public-demo\settings.env.example "$H\settings.env"            # then edit it
uv run --project backend python scripts\generate_local_tls.py --out "$H\tls"
```

- `generate_env.py --output` writes new random secrets to that file. It does not touch the
  repository's `.env`, and this folder never uses it.
- Add the two ledger keys to `secrets.env` yourself:
  `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID` and `NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY`. The stack
  refuses to start without a ledger.
- Never paste any of these values into a chat, a ticket or a log.

Status: the layout and every refusal of the script are **rehearsed**. `icacls` and running
`generate_env.py --output` into a new folder are **not rehearsed**.

## 2. Start, look, stop

```powershell
$S = 'deploy\public-demo\orbyte-demo.ps1'; $H = 'C:\ProgramData\Orbyte'
powershell -NoProfile -ExecutionPolicy Bypass -File $S config -OrbyteHome $H   # validates; starts nothing
powershell -NoProfile -ExecutionPolicy Bypass -File $S start  -OrbyteHome $H   # waits until healthy
powershell -NoProfile -ExecutionPolicy Bypass -File $S status -OrbyteHome $H
powershell -NoProfile -ExecutionPolicy Bypass -File $S check  -OrbyteHome $H   # exit 0 / 1 / 2
powershell -NoProfile -ExecutionPolicy Bypass -File $S stop   -OrbyteHome $H   # data is kept
```

- The Compose project is called `orbyte` unless you pass `-Project`. Its volumes hold the data;
  never change the name on a running installation.
- The first owner: add `NEXUS_PROD_SIGNUP_ENABLED=true` to `settings.env`, `start`, sign up in the
  browser, remove the line, `start` again. The script warns while sign-up is open.
- There is no "remove" command on purpose. Never run `docker compose down -v`.
- `start` waits until every service is healthy, **then checks for itself that the core services
  are running** and fails with their names if one is not. Do not rely on a start that printed
  anything other than `started: N services running`.

**Measured in the local rehearsal** (campaign report, section 15): a start from stopped takes
about 60 s; `stop` about 26 s, with every product service exiting cleanly; after a restart the
data is identical and the model answers.

### When something is wrong

| What happened | What you see | What to do |
|---|---|---|
| The api (or any service) died | `check` exits 2 and names it; visitors get "The Orbyte API is not reachable" (502) while the landing page still loads | `start`. **Docker does not bring a killed container back by itself** (rehearsed: it stayed down). Rehearsed recovery: 17 s. |
| A worker died in the middle of an agent run | the run stays "running" | `start`. The run is picked up again after its lock lapses (about a minute) and finishes once. Rehearsed. |
| `check` warns `dead_letters: dlq.default holds N message(s)` | a background message was not consumed | Usually a scheduler tick that expired while the worker was down (15-second lifetime, by design; the schedule catches up by itself). Confirm with `docker compose ... exec worker nexus schedule status` (no `lost` runs). Then clear it: `docker exec <project>-rabbitmq-1 rabbitmqctl purge_queue dlq.default`. Anything in another dead-letter queue deserves a look before you clear it. |
| `check` warns about memory | a container is at 85 % of its limit or more | For the api: `docker restart <project>-api-1` and report it. Do not raise limits without measuring. |
| The machine restarted | Docker Desktop must be running first | `start`, then `check`. Not rehearsed across a real reboot. |

## 3. How visitors would reach it (not done here)

The script refuses any bind address other than `127.0.0.1`. A tunnel program on the same machine
is the only way in, and no port is opened on the router or in Windows Firewall.

- **Proxy mode** (`NEXUS_WEB_TLS_MODE=proxy`): the tunnel terminates TLS and forwards plain HTTP to
  `127.0.0.1:NEXUS_WEB_HTTP_PORT`. `NEXUS_WEB_TRUSTED_PROXIES` must be the one address those
  connections arrive from. **Rehearsed locally with a stand-in proxy**: the visitor's own address
  reaches the site, a forged `X-Forwarded-For` is not believed, the sign-in limit applies per
  visitor, and answers stream.
- In proxy mode the web container's own TLS port is still published (on
  `NEXUS_WEB_HTTPS_PORT`) but nothing listens on it. Keep that port away from 443.
- **Any program on this workstation can reach the site directly and would be trusted as "the
  proxy".** That is acceptable on a machine only you use; it is the reason the bind address must
  stay `127.0.0.1`.
- A real tunnel is **not rehearsed**: see `tailscale-serve-plan.md`. The Tailscale client is
  installed and signed in on this workstation, but the tailnet refuses Serve and Funnel until an
  administrator enables them.

## 4. Backups, and the encrypted copy elsewhere

`orbyte-demo.ps1 backup` does, in order: a verified dump (`deploy/backup/nexus_backup.py create`),
the 30-day prune of local sets, and, when `offsite.env` exists, an encrypted copy
(`deploy/backup/nexus_backup_offsite.py upload`).

The copy: the dump is encrypted on this machine with `gpg --symmetric` (AES-256), uploaded,
**downloaded again and compared byte for byte**, and only then marked complete in the store.
Nothing is uploaded unencrypted. Nothing is ever deleted from the store by the tool.

Get a copy back (any machine with `gpg` and Python):

```powershell
python deploy\backup\nexus_backup_offsite.py fetch --endpoint <url> --bucket <bucket> `
  --credentials-file "$H\backup-store.env" --passphrase-file "$H\backup.pass" --out C:\restore
```

It checks the stored ciphertext against its manifest, decrypts, and checks the dump against the
checksum taken at backup time. Then restore as in `deploy/backup/README.md`.

**Rehearsed** against a local S3-compatible store: the round trip, a wrong passphrase, and a store
that returns altered bytes on download (both the fetch and the upload's read-back refuse it).

### If the store is Backblaze B2 (from its documentation, read 2026-12-05; not rehearsed)

- Endpoint `https://s3.<region>.backblazeb2.com`; HTTPS only; Signature Version 4 only; the
  region is fixed for the account. Bucket names are 6 to 63 characters and globally unique.
- "You cannot use your master application key with the S3-Compatible API": create an
  **application key limited to the one bucket**.
- Capabilities for the backup key: `listFiles`, `readFiles`, `writeFiles`, and
  `listAllBucketNames` ("required for compatibility with SDKs"). **Leave out `deleteFiles`**: the
  key then cannot permanently delete a version.
- "Buckets in Backblaze B2 are versioned by default." A key with `writeFiles` can still hide or
  overwrite a file, but the earlier version stays. Set the bucket's lifecycle to "Keep prior
  versions for this number of days: 30" so that old and hidden versions expire by themselves.
  Hidden versions count towards storage until then.
- "First 10GB storage is always free"; "No credit card required". Do not add a payment method.
- Create a **second** bucket and key in the same way for the deletion ledger. The ledger key
  needs `listFiles`, `readFiles`, `writeFiles`, `listAllBucketNames`.
- **Not documented by Backblaze, to be tested first:** whether uploads with the AWS SDKs' newer
  checksum framing are accepted. Orbyte's ledger client uses that framing by default. The local
  rehearsal showed that a store which refuses it makes purges fail safe (nothing is deleted), and
  that two environment variables on the retention worker, `AWS_REQUEST_CHECKSUM_CALCULATION` and
  `AWS_RESPONSE_CHECKSUM_VALIDATION`, both `when_required`, make the client compatible without
  changing the application. The shipped Compose files do not set them; doing so needs a small
  override file and the owner's decision.

## 5. Scheduled tasks

`tasks\register-tasks.ps1 -OrbyteHome <folder>` prints the two definitions and changes nothing:

| Task | When | Runs |
|---|---|---|
| Orbyte backup | daily 02:00 | `orbyte-demo.ps1 backup` |
| Orbyte ops check | every 15 minutes | `orbyte-demo.ps1 check` |

Add `-Apply` to register them for your account (no stored password, no elevated rights; they run
only while you are logged on). Each run appends to `logs\`, and its exit code is the task's
"Last Run Result". Remove them with
`Unregister-ScheduledTask -TaskName 'Orbyte backup','Orbyte ops check'`.

Status: the two commands are **rehearsed**; the definitions were previewed; **no task has been
registered**. Nothing sends a message when a check fails: you have to look, or add a notification.
`gpg` must be on the PATH of the account that runs the backup task, or name it with `GPG=` in
`offsite.env` (for example the `gpg.exe` that comes with Git).

## 6. Still needs the owner's approval

Creating any account (storage, probe); using the existing tailnet for this; creating buckets or
keys; uploading anything to a real store; enabling Serve or Funnel; anything
that makes this workstation reachable from another machine.
