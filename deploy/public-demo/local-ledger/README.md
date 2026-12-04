# Local deletion-ledger store (demo only)

The production stack refuses to start without a deletion ledger on an HTTPS store that is not the
document store. For a demonstration that has no external storage account yet, these files run a
second, separate store **on the same machine**.

**This is not what production needs.** The ledger exists so that restoring an old backup can never
bring deleted data back, even after this machine is lost. A ledger on the same disk is lost with
it. Use this for a demo with sample data only, and move to a real external bucket
([../../backup/README.md](../../backup/README.md)) before holding anything that matters.

| File | Purpose |
|---|---|
| `local-ledger.override.yml` | Adds `ledger-backend` (its own SeaweedFS, volume and identity) and `ledger-store` (its HTTPS front), and makes the retention worker trust that front's CA. Included by `orbyte-demo.ps1` when `settings.env` has `ORBYTE_LOCAL_LEDGER=true`. |
| `ledger-store.sh` | Starts the store with one identity limited to the ledger bucket. |
| `tls-front.py` | Terminates TLS in front of the store. |
| `make-certs.py` | Creates the private CA and the certificate for the name `ledger-store`. |

Set up (PowerShell, repository root; `$H` is your ORBYTE_HOME):

```powershell
uv run --project backend python deploy\public-demo\local-ledger\make-certs.py --out "$H\ledger-tls"
```

In `settings.env`: `ORBYTE_LOCAL_LEDGER=true`, `ORBYTE_LOCAL_LEDGER_TLS_DIR=<$H>/ledger-tls`,
`NEXUS_RETENTION_LEDGER_ENDPOINT_URL=https://ledger-store:8443`, `NEXUS_RETENTION_LEDGER_BUCKET=orbyte-ledger`.
In `secrets.env`: any two random values for `NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID` and
`NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY` (they are this local store's own identity).

The certificate lasts 397 days. Before it expires, move the old files aside, run `make-certs.py`
again and restart the stack.
