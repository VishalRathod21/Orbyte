# Orbyte: security and data handling overview

A summary for someone deciding whether and how to run Orbyte. The details, with the reasons, are
in the decision records ([adr/](../adr/)), [identity-and-access.md](../identity-and-access.md),
[security-headers.md](../security-headers.md), [rag-trust.md](../rag-trust.md) and
[deploy/backup/README.md](../../deploy/backup/README.md).

**What has been checked, and where:** everything below was tested on a workstation, including a
full integration suite (1,306 tests) and negative tests through the real API. **Nothing has been
tested on a public host or by an outside security review.**

## Where data lives

| Data | Where | Leaves the machine? |
|---|---|---|
| Accounts, workspaces, document text and metadata, conversations, agent runs, audit log | PostgreSQL (`pgdata` volume) | No |
| Uploaded files | The S3-compatible object store in the stack (`seaweedfs` volume) | No |
| Search vectors | Qdrant, on an internal network with no route out | No |
| Questions, passages and answers | Sent to the model server. With the shipped profiles this is the local Ollama container, on an internal network with no route out | **No**, unless you configure an external provider yourself |
| Deletion ledger (ids and times of deletions; no content) | A **separate** S3-compatible store that you provide | Yes, by design: it must survive the loss of this machine |
| Backups | Where you put them | Only if you copy them off the machine (you should, encrypted) |
| Logs | Docker's rotating JSON logs | No. Logs carry no passwords, tokens, keys, cookies or document text |

Orbyte sends no e-mail and no telemetry, and calls no outside service unless you configure one.

## Isolation between workspaces

- Every table with workspace data has row-level security, enabled **and forced**, so even the
  table's owner role cannot read across workspaces. The application connects as a role that
  cannot bypass it.
- Each request and each background task runs in exactly one workspace's context.
- Vectors and files are separated per workspace as well.
- Tested with three workspaces and their literal secret strings as search queries, with
  concurrent load, and directly in the database as the application role: no leak in any check.

## Sign-in, sessions and keys

- Passwords are hashed with Argon2id. Self sign-up is off by default.
- Short-lived signed access tokens (Ed25519) and opaque refresh tokens in `Secure`,
  `SameSite=Strict` cookies; CSRF protection; one origin only, no CORS.
- Revoking a session, a membership or an API key takes effect immediately and is final.
- API keys carry a role, expire (90 days by default), and are stored as a hash; the full key is
  shown once.
- Rate limits: 30 sign-ins a minute per address, 5 sign-ups an hour, with delays for repeated
  failures. If the rate limiter's store is unavailable, sign-in is refused rather than left open.

## The web surface

- One public entry point (nginx). Nothing else has a published port.
- TLS at the web server, HSTS, a strict Content-Security-Policy and other security headers; requests for any other host name are refused.
- The API documentation pages are off in production. `/metrics` is closed unless a token is set.

## Models, agents and tools

- Answers are built only from passages retrieved from the asking workspace, and are checked
  against those passages. When the evidence is not there, the answer is declined.
- Documents are screened for instruction-like text when they are ingested. **This screening is
  weak** (it caught 7 % of independently written attacks): treat document content as untrusted
  and do not rely on it as a defence.
- A tool call that needs approval waits for a person with the approval permission; decisions
  follow the role rules and are audited. A call that is not safe to repeat is never sent twice, even after a crash;
  if its outcome is unknown, that is recorded for a person to check.
- Tool servers are configured by the operator only. Their credentials stay on the server.

## Deletion and retention

- Deleted documents are purged after a grace period (7 days by default): file, text, vectors and
  derived rows. Conversations, agent runs, evaluation text and audit rows have their own periods.
- A purge first writes its intent to the separate deletion ledger and reads it back. If the
  ledger cannot be reached, nothing is deleted.
- Restoring a backup brings deleted data back until the ledger is replayed; the restore
  procedure replays it **before** the application serves traffic. Tested on the release images.
- Legal holds stop purging in their scope. Workspace owners cannot see or lift them.
- Backups are kept 30 days. A backup taken before a deletion still contains the deleted data
  until it ages out. Orbyte does not claim otherwise.

## Secrets

- Generated on the machine by `scripts/generate_env.py`; there are no default passwords, and the
  stack refuses to start when one is missing.
- Secrets are never in the images, the source archive or the logs (scanned with two tools; see
  the Milestone 7 report, sections 15.15 and 15.16).
- Certificates for the ledger store and the document store are verified, including the host name.

## What is not covered

- No outside penetration test or audit. No vulnerability scan of the images was possible offline.
- No multi-factor sign-in or single sign-on.
- Strong prompt-injection defence.
- High availability: one machine.
- A public deployment: firewall rules, public certificates, off-machine backups and an outside
  probe are described in the [runbook](../amd64-runbook.md) but have never been carried out.

## Reporting a problem

There is no public issue tracker for this release. Report security problems privately to the
person who operates your installation.
