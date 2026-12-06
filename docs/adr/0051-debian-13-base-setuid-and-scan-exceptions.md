# ADR-0051: Debian 13 base image, no setuid programs, reviewed scan exceptions

- **Status:** Accepted
- **Date:** 2026-12-06
- **Supersedes:** decision 3 of ADR-0029 (the base image stays on Debian 12).

## Context

The backend image and the cloud-demo API image were built on `python:3.12-slim-bookworm`. A scan
on 2026-12-06 found 80 CRITICAL and HIGH operating-system findings in each (27 CVEs in 9 Debian
source packages), none with a fixed package in Debian 12. CI passed, because its scan counts
only findings that have a fix. None of the 27 was reachable from Orbyte, but nothing recorded
that, and nothing would have flagged a new one.

The images also carried eleven setuid or setgid programs from the base image. Under Compose
they are inert (`no-new-privileges`, no capabilities). A container host that does not set that
option leaves them usable by any process in the container.

ADR-0029 had left the move to Debian 13 to a separate, CI-verified change.

## Decision

1. **Both images build on `python:3.12-slim-trixie` (Debian 13).** One build argument
   (`PYTHON_IMAGE`) goes back to Debian 12.
2. **The images clear setuid and setgid from the eleven programs, by name,** after the security
   updates, and the build fails if any other regular file has either bit. Nothing in Orbyte
   changes user.
3. **CI scans the backend image twice.** The existing scan (findings with a fix, no exceptions)
   is unchanged. A second scan includes findings without a fix and passes only those listed in
   `deploy/security/trivy-exceptions.yaml`: one entry per CVE, limited to named packages, with
   reason, evidence, review date and an expiry date. A unit test rejects wildcards, entries
   without packages or expiry, and exceptions on the first scan.
4. **The owner reviews the list at each release.** Procedure: `deploy/security/README.md`.

## Consequences

- CRITICAL findings fall from 2 to 0 and HIGH from 78 to 47; distinct CVEs from 27 to 11.
  Twenty CVEs are gone. Seven remain. Four are new: Debian 13's newer util-linux has flaws in
  `mount` and `nsenter` that Debian 12's does not. Three of the four need setuid `mount`, which
  decision 2 removes; the scanner still reports them, so they are recorded as mitigated.
- CI can now fail without a code change: when a new HIGH or CRITICAL CVE without a fix is
  published for an installed package, and on the day the exceptions expire (2027-03-06). That
  is intended. The remedy is a review, not a wider exception.
- The eleven remaining CVEs are accepted on the evidence in the exception file. Two facts
  carry most of it: Orbyte's code starts no external program and opens no SQLite database.
- Before this change the model-cache job, the Compose smoke test and the production browser
  tests were repeated on the Debian 13 image (ADR-0029 and `docs/rag-trust.md` asked for that).
  The RAG evaluations run on the host, not in the image, so the image was checked another
  way: it embeds every text of the evaluation datasets to the same bytes as the Debian 12
  image.
- The images already deployed on the workstation are older builds on Debian 12 and are not
  changed by this decision.

## Alternatives considered

- **Stay on Debian 12 and record 27 CVEs as not reachable.** More findings, two of them
  CRITICAL, for no benefit.
- **Alpine.** ONNX Runtime publishes no wheels for musl.
- **Distroless or Wolfi.** A redesign of the image. Copying libraries by hand would hide them
  from the scanner without fixing them.
- **Remove the `mount` package.** The scanner reports the CVEs against every package built from
  util-linux, most of them essential, so the findings would stay.
- **A sweep that clears setuid from every file found.** It would hide a change in the base
  image. Naming the files and failing on anything else makes the change visible.
- **Exceptions by package or by severity.** They would also hide the next CVE.
