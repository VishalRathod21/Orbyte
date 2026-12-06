# syntax=docker/dockerfile:1.7
# One image, four roles: the entrypoint selects `api | worker | beat | migrate`.
# Build context: ./backend   (docker build -f deploy/docker/backend.Dockerfile backend)

# Debian 13 (trixie). Debian 12 (bookworm) carried 27 HIGH/CRITICAL CVEs with no fix in that
# release; trixie removes 20 of them (deploy/security/README.md). To go back, build with
# --build-arg PYTHON_IMAGE=python:3.12-slim-bookworm; nothing else here depends on the release.
ARG PYTHON_IMAGE=python:3.12-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.9

FROM ${UV_IMAGE} AS uv

# ------------------------------------------------------------------------------ builder
FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src

# Dependencies first (cached layer), strictly from the lockfile.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Then the project itself, installed non-editable so /src is not needed at runtime.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# ------------------------------------------------------------------------------ runtime
FROM ${PYTHON_IMAGE} AS runtime
# licenses: Orbyte's own licence only. Third-party components in the image keep theirs; they
# are listed in /usr/share/doc/orbyte/NOTICE.
LABEL org.opencontainers.image.title="nexus-backend" \
      org.opencontainers.image.description="Nexus AI backend (api/worker/beat/migrate)" \
      org.opencontainers.image.licenses="Apache-2.0"

# ORT_DISABLE_TELEMETRY: ONNX Runtime otherwise sends usage telemetry to Microsoft (observed in the
# G2.6 review); Nexus processes make no outbound calls they do not intend.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ORT_DISABLE_TELEMETRY=1 \
    PATH=/opt/venv/bin:$PATH

# Debian security updates. The official Python base image lags behind Debian's security
# archive: on 2026-12-05 the bookworm one shipped libpam, libzstd1 and zlib1g with HIGH findings
# that already had fixed packages (CVE-2025-6020, CVE-2026-124851, CVE-2026-85091), which fails
# the Trivy gate in CI. Upgrading installed packages only: nothing new is installed and the
# lists are removed.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get upgrade --yes --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

# No program in the image has to change user: every role runs as uid 10001, which has no password
# and no login shell. The base image's setuid and setgid programs are therefore dead weight that a
# process could use to gain privileges on a host that does not set no-new-privileges (several
# util-linux CVEs are in setuid `mount`). The programs are named, not found by a sweep, so that a
# new one is noticed: the build fails if a named file is missing or if any other regular file
# still has either bit. Directories (/var/mail, /var/local) are left alone: on a directory the
# bit only sets the group of new files.
RUN chmod u-s,g-s \
      /usr/bin/chage /usr/bin/chfn /usr/bin/chsh /usr/bin/expiry /usr/bin/gpasswd \
      /usr/bin/mount /usr/bin/newgrp /usr/bin/passwd /usr/bin/su /usr/bin/umount \
      /usr/sbin/unix_chkpwd \
 && left="$(find / -xdev -type f \( -perm -4000 -o -perm -2000 \) -print)" \
 && if [ -n "$left" ]; then echo "setuid/setgid files not reviewed:" >&2; echo "$left" >&2; exit 1; fi

# The base image's own pip is never used at runtime (the application runs from /opt/venv, which
# has no pip) and carried known vulnerabilities in the G2.5 Trivy scan: remove it.
RUN /usr/local/bin/python3 -m pip uninstall --yes --root-user-action=ignore pip

RUN groupadd --system --gid 10001 nexus \
 && useradd --system --uid 10001 --gid nexus --no-create-home --shell /usr/sbin/nologin nexus

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
# Orbyte's licence and the third-party notices (copies of the repository's LICENSE and NOTICE).
COPY --chmod=0444 LICENSE NOTICE /usr/share/doc/orbyte/
# Mount point of the embedding model cache volume (G2.3, ADR-0026). Owned by the runtime user, so
# Docker seeds a fresh named volume with this ownership and the download job can write to it.
# The image itself contains no model.
RUN mkdir /models && chown 10001:10001 /models

# Non-root; compatible with a read-only root filesystem (writable /tmp via tmpfs).
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["nexus"]
CMD ["api"]
