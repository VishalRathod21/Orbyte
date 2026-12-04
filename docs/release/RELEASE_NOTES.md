# Orbyte release notes

## RC1 with Orbyte branding (Milestone 7.3, 2026-12-05)

**Status:** local release candidate, accepted with documented limitations. Not deployed on a
public host. No artifact has been published.

### Images

| Image | Tag | Note |
|---|---|---|
| Backend | `nexus-backend:m7-rc1-f7` | Unchanged since RC1 acceptance (`sha256:16c71a95…`) |
| Web | `nexus-web:orbyte-m73` | New: the Orbyte name and mark, and the re-recorded demonstration. Replaces `nexus-web:m7-rc1-a6` for new installations |

Image names keep `nexus-`; see "Naming" in the [overview](README.md).

### Changed

- **The product is now called Orbyte.** The landing page, sign-in and sign-up screens, navigation,
  messages, page titles, the favicon, the social preview image and the web server's two error
  messages use the new name and a new orbital mark. Nothing a program depends on was renamed:
  settings, commands, cookies, API-key prefix, queue and metric names are as before, so an
  existing installation needs no change beyond the new web image.
- **The approval demonstration was recorded again** with the new interface. It is still
  explicitly labelled as pre-recorded and not live.
- **New: an operational check**, `deploy/ops/nexus_ops_check.py`. It reads the stack's health,
  restarts, memory against limits, queues, readiness, backup age and disk space, and exits
  non-zero when something needs a person, so a scheduler can alert on it. It changes nothing.
- **New: an operator's runbook** for one AMD64 host, [amd64-runbook.md](../amd64-runbook.md).
- **The source-archive command** no longer ships caches and build output.

### Verified in this step (workstation only)

- The two-user memory check on the final image pair: under the 10 GiB limit.
- A real restore followed by the deletion-ledger replay on the release images: what was deleted
  after the backup is deleted again before the application serves traffic.
- The browser tests and the outside check against the rebranded web image.

Exact results: [docs/reports/milestone-7-3/README.md](../reports/milestone-7-3/README.md).

### Not changed

- The backend image, the database schema (revision 0029), every limit and threshold, and the
  model profiles.

### Known issues

See "Known limitations" in the [overview](README.md). In particular: approvals are not live on
the public-demo profile; only plain-text and Markdown uploads; four backend texts still show the
old name.

## RC1 (Milestone 7.2, 2026-12-02 to 2026-12-05)

The first release candidate for AMD64: official images, the public-demo profile
(`llama3.2:3b` only, two CPUs), fixes F-6 (certificate host names are verified for the ledger and
document stores) and F-7 (model threads match the CPU set), and the local acceptance campaign.
Full record: [docs/reports/milestone-7/README.md](../reports/milestone-7/README.md), section 15.
