# Image security: base image, setuid programs, scan exceptions

This directory holds the reviewed exceptions for the vulnerability scan of the backend image
(`trivy-exceptions.yaml`). This file explains what the scans enforce and how to review the list.
Decision record: [ADR-0051](../../docs/adr/0051-debian-13-base-setuid-and-scan-exceptions.md).

## What the images are built on

`deploy/docker/backend.Dockerfile` and `deploy/cloud-demo/api.Dockerfile` build on
`python:3.12-slim-trixie` (Debian 13). They install Debian's security updates and then clear
setuid and setgid from the eleven programs the base image ships with either bit:

`chage`, `chfn`, `chsh`, `expiry`, `gpasswd`, `mount`, `newgrp`, `passwd`, `su`, `umount`
(`/usr/bin`) and `unix_chkpwd` (`/usr/sbin`).

No role needs them: every process runs as uid 10001, which has no password and no login shell.
The programs are named in the Dockerfile. The build fails if one is missing or if any other
regular file still has either bit, so a change in the base image is noticed. The web image
(Alpine) has no setuid or setgid file.

Clearing the bits removes a way to gain privileges on a host that does not set
`no-new-privileges` (the Compose files set it; a container host may not). It does not change
what a scanner reports: scanners compare package versions, so the `mount` CVEs below stay
visible. They are recorded as mitigated, not fixed.

## What CI enforces

The job "Build image, scan, compose smoke test" scans the built image twice with Trivy, for
CRITICAL and HIGH findings:

1. **Findings with a fix available.** Reads no exception file. Any finding fails the job. An
   excepted CVE therefore fails here as soon as Debian publishes a fixed package.
2. **All findings, including those without a fix.** Reads `trivy-exceptions.yaml`. A finding
   passes only if an unexpired entry names its CVE and its package. Any other finding fails the
   job, including a new CVE in a package that already has an exception. The step's report lists
   the excepted findings as suppressed, with the recorded reason.

The cloud-demo API image is not built in CI. Its operating-system layer comes from the same
Dockerfile text as the backend image (a unit test compares them), so scan it by hand before a
release with the same two commands (below).

## Exceptions in force

Reviewed 2026-12-06 on `nexus-backend:orbyte-rc4` and `orbyte-cloud-api:rc4` (Debian 13.8, Trivy
database of 2026-12-06T01:12Z). All are HIGH, and none has a fixed package in Debian 13. All
expire on 2027-03-06.

| CVE | Source package (version) | Disposition | Why |
|---|---|---|---|
| CVE-2026-76642 | util-linux (2.41.5-0+deb13u1) | Mitigated | Needs setuid `mount`; the bit is cleared and nothing runs as root |
| CVE-2026-78409 | util-linux (2.41.5-0+deb13u1) | Mitigated | Same |
| CVE-2026-78410 | util-linux (2.41.5-0+deb13u1) | Mitigated | Same |
| CVE-2026-78408 | util-linux (2.41.5-0+deb13u1) | Not reachable | Needs a privileged process to run `nsenter --join-cgroup`; nothing does |
| CVE-2026-54369 | acl (2.3.2-2) | Not reachable | libacl is used only by `cp`, `mv`, `tar` and similar, which Orbyte never runs |
| CVE-2025-69720 | ncurses (6.5+20250216-2) | Not reachable | No process loads ncurses; there is no terminal |
| CVE-2026-119373 | sqlite3 (3.46.1-7+deb13u2) | Not reachable | The library is loaded, but no SQLite database is ever opened |
| CVE-2026-119374 | sqlite3 (3.46.1-7+deb13u2) | Not reachable | Same |
| CVE-2026-119379 | sqlite3 (3.46.1-7+deb13u2) | Not reachable | Same |
| CVE-2026-16742 | systemd (257.13-1~deb13u1) | Not applicable | The flaw is in `systemd-homed`, which is not in the image |
| CVE-2026-9538 | perl (5.40.1-6+deb13u1) | Not applicable | The flaw is in `Archive::Tar`, which is not in `perl-base` |

Each entry in `trivy-exceptions.yaml` carries the binary packages and versions it was reviewed
for, the scanner reference, the reason, the evidence, the review date and the expiry date.

"Not reachable" rests on two facts about Orbyte's own code that a change could undo: it starts
no external program, and it opens no SQLite database. Third-party Python packages were checked
for these two uses only as far as the processes' loaded libraries show.

## Reviewing

Review at every release, when a listed package changes version, and before the expiry date.
The owner approves each entry again; an entry is never extended without a new review.

1. Build the image and scan it with a current database:

   ```
   trivy image --severity CRITICAL,HIGH --ignore-unfixed --exit-code 1 <image>
   trivy image --severity CRITICAL,HIGH --exit-code 1 --show-suppressed \
     --ignorefile deploy/security/trivy-exceptions.yaml <image>
   ```

2. For every entry, check that the evidence still holds: the setuid inventory
   (`find / -xdev -type f \( -perm -4000 -o -perm -2000 \)` in the image prints nothing), the
   libraries the running processes map, the programs present, and that `backend/src` still
   starts no external program and opens no SQLite database.
3. Remove entries whose finding is gone. For the rest, update the versions and the review date
   and set a new expiry date at most 120 days ahead.
4. A new finding needs its own entry with its own evidence. Do not widen an existing entry, add
   an entry without packages, or exclude a severity or a whole package.
