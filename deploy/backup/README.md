# Backups, 30-day retention and restore (Milestone 4.1)

The approved policy: **database backups are kept for 30 days**. A backup taken before a deletion
still holds the deleted data until it ages out. Nexus never claims a deleted document was removed
from an existing backup or provider snapshot. A restore must re-apply every deletion made after
the backup **before the API serves traffic**.

## What protects deletions across a restore: the deletion ledger

- **Where it lives:** a **dedicated bucket** with its **own S3 identity**:
  - only the retention-worker holds those credentials;
  - the document identity can't read or write the ledger, and the ledger identity can't touch
    documents (tested).
- **Production: an independent failure domain (required).** The ledger must be on a **separate
  S3-compatible service**: another provider, another account with its own credentials and
  snapshots, or at least another region, so that no failure, rollback or snapshot restore of the
  document storage can affect it.
  - `docker-compose.prod.yml` requires `NEXUS_RETENTION_LEDGER_ENDPOINT_URL` (https),
    `NEXUS_RETENTION_LEDGER_BUCKET`, `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID` and
    `NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY` (optional `NEXUS_RETENTION_LEDGER_REGION`), and
    no longer creates a ledger bucket or identity on its own SeaweedFS.
  - The retention-worker refuses to start (`NEXUS_ENV=staging|production`) when the ledger
    endpoint is missing (no fallback to the document endpoint), is not https, or equals the
    document storage endpoint (or AWS S3's endpoint in the documents' region); and when the bucket
    or credentials are the documents'.
  - **A separate bucket on the same storage server is not an independent failure domain.** The
    check compares endpoints; it cannot prove two different hostnames are different servers. That
    is the operator's responsibility.
  - Local development (`docker-compose.yml`) keeps the ledger bucket on the local SeaweedFS for
    convenience; that is not a production arrangement.
- **What it records:** every deletion event, with ids and times only:
  - document and conversation deletions;
  - purges, user erasures;
  - API-key and membership revocations.
- **How it's written:**
  - **purges are write-ahead:** before a purge deletes anything (vectors, bytes, rows, redactions,
    an erasure), its **purge intent** is written to the ledger and read back. The database refuses
    every destructive purge step without such an intent, and with the ledger unavailable nothing
    is deleted. A restore re-applies purges from their intents even if nothing else reached the
    ledger;
  - every other event is queued in the database **in the same transaction** as the deletion, by
    a trigger;
  - within a minute (and right after each purge) the retention-worker writes it to the bucket,
    reads it back, and only then dequeues it;
  - a failed write keeps it queued; concurrent workers take disjoint events.
- **Back it up separately**, on its own schedule (it only grows, and is small). **Never restore it
  from an older snapshot together with the documents.**

## Install the schedule (before production)

```sh
sudo deploy/backup/install-schedule.sh /var/backups/nexus            # systemd timer, daily 02:00
sudo deploy/backup/install-schedule.sh /var/backups/nexus cron       # or /etc/cron.d
```

Each run does two things:
- `nexus_backup.py create`:
  - a superuser `pg_dump -Fc` through the compose `postgres` service;
  - a `.sha256` and a `.json` manifest;
  - verification with `pg_restore --list`; a failed backup is deleted, never kept.
- `nexus_backup.py prune`:
  - deletes sets older than 30 days, never the newest verified one;
  - deletes old sets only once a newer verified one exists.

Keep the directory readable by operators only; copies off the host follow your storage policy,
with the same 30 days.

**Object storage** (documents) and **Qdrant** snapshots follow the provider's own snapshot model;
give them the same 30-day expiry. They can contain a purged document's bytes or vectors until they
expire. A restore deletes them again through the ledger replay. Nothing deletes one document from
inside an existing snapshot. Qdrant can also be rebuilt by re-indexing.

## Restore (application traffic stays off until step 5)

1. **Stop the application services:**
   `docker compose ... stop web api worker ingest-worker agent-worker agent-resume-worker retention-worker beat`.
2. **Restore PostgreSQL** into an empty database bootstrapped with `bootstrap.sql`, **as the
   superuser, keeping ownership.** Do not pass `--no-owner`: the purge functions must stay owned
   by `nexus_retention`.
   ```sh
   docker compose ... exec -T postgres sh /docker-entrypoint-initdb.d/10-nexus-bootstrap.sh
   docker compose ... exec -T postgres pg_restore -U postgres -d nexus --exit-on-error < nexus-<time>.dump
   docker compose ... run --rm migrate
   ```
   Restore the document bucket (and Qdrant, if you use its snapshots) from the matching snapshot.
   **Leave the ledger bucket as it is.**
3. **Re-apply the deletions** with the purge credentials:
   ```sh
   docker compose ... run --rm retention-worker retention replay --since <backup time, ISO 8601>
   ```
   - Documents and conversations deleted after the backup are deleted again.
   - Documents purged after it are purged again: rows, the restored bytes and vectors.
   - Erased users are erased again.
   - API keys revoked after it are revoked again.
   - **Every session of every workspace ends**, so users sign in again.
   - One sweep follows; it also re-expires every time-based class.
4. **Act on `operator_actions` in the output.**
   - A membership removed after the backup is listed as `remove_member`: remove it again through
     the normal member removal. The purge role cannot remove members, by design.
   - Then re-run the replay if it reported `refused_active_membership` for an erasure.
5. **Start the services.**

**Recovery point of the ledger:**
- **Purges: none.** No purge deletes anything before its intent is in the ledger.
- **Other events** (a document or conversation deleted by a user, an API key or membership
  revoked) reach the ledger within a minute of the deletion. A disaster inside that minute loses
  the newest of them together with the other database writes of that minute: the restored
  database shows such an item as not deleted (nothing of it was destroyed yet, since purges wait
  for their grace period), and an API key revoked in that minute works again until revoked again.
  Every session is revoked by the replay regardless.

## Verified in this milestone (disposable environments only)

- **Integration tests:**
  - `tests/integration/test_retention_ledger.py`:
    - the ledger bucket's separate identity;
    - outbox durability, including a failing ledger store and two concurrent writers;
    - the database **and an older document-bucket snapshot** restored with the ledger kept,
      replayed before traffic. No purged content is reachable, the revoked key stays revoked,
      every session is revoked, and the removed membership is listed for the operator.
  - `tests/integration/test_retention_ledger_durability.py` (final follow-up): a crash at every
    boundary of the purge sequence (in-process, SIGKILL, database connection loss), the ledger
    unavailable, the database refusing purges without a durable intent, concurrent sweeps, and
    recovery from intents alone after a restore;
  - `tests/unit/test_retention_ledger_config.py`: shared document storage refused in production;
  - `tests/unit/test_backup_retention.py`: 30-day pruning and last-good protection.
- **Linux container drill** (`docs/reports/milestone-4-1/evidence/stack/backup_restore_drill.py`)
  on a disposable Compose stack:
  - host-level scheduled backups, verified;
  - expiry;
  - a full restore of the database and the document bucket, with the ledger replayed through
    the real `retention-worker` service before the API started.
  - Results: [README §C/§D](../../docs/reports/milestone-4-1/README.md).
- **Not done:**
  - no backup of the pilot database was taken, pruned or restored;
  - the systemd timer was not installed on a Linux host. The schedule was validated with this
    Windows host's Task Scheduler, running the same commands.
