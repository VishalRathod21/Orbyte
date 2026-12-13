# syntax=docker/dockerfile:1.7
# The API of the Orbyte cloud demo (deploy/cloud-demo/README.md), for a container host that has
# no volumes: the standard backend image plus the embedding model files and a start script.
#
# Root-context mirror of deploy/cloud-demo/api.Dockerfile (context: .).
# Kept in sync with deploy/cloud-demo/api.Dockerfile by test_cloud_demo_files.py.
#
# Everything from here to the marker "end of the shared part" is deploy/docker/backend.Dockerfile,
# unchanged. backend/tests/unit/test_cloud_demo_files.py fails when the two drift apart.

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
COPY backend/pyproject.toml backend/uv.lock backend/README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Then the project itself, installed non-editable so /src is not needed at runtime.
COPY backend/src ./src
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
COPY backend/alembic.ini ./
COPY backend/migrations ./migrations
# Orbyte's licence and the third-party notices (copies of the repository's LICENSE and NOTICE).
COPY --chmod=0444 backend/LICENSE backend/NOTICE /usr/share/doc/orbyte/
# Mount point of the embedding model cache volume (G2.3, ADR-0026). Owned by the runtime user, so
# Docker seeds a fresh named volume with this ownership and the download job can write to it.
# The image itself contains no model.
RUN mkdir /models && chown 10001:10001 /models

# ---------------------------------------------------------------------- end of the shared part
USER 10001:10001

# ------------------------------------------------------------------------------ model
# The pinned embedding model (about 67 MB, public Hugging Face repository, no account). The
# pull verifies every file's size and SHA-256 and runs one embedding; the API verifies the files
# again before it loads them. Built into the image because the host has no persistent disk.
# A local build without network access can supply the files instead:
#   docker build --build-context model=<directory containing models/fastembed> ...
FROM runtime AS model
ENV HOME=/tmp \
    HF_HOME=/tmp/huggingface \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HUB_DISABLE_XET=1
RUN nexus embedding-model pull --cache-dir /models/fastembed

# ------------------------------------------------------------------------------ cloud-demo
FROM runtime AS cloud-demo
LABEL org.opencontainers.image.title="nexus-backend-cloud-demo" \
      org.opencontainers.image.description="Orbyte API for the read-only cloud demo"
COPY --from=model --chown=10001:10001 /models/fastembed /models/fastembed

# Nothing is downloaded at run time.
ENV HF_HUB_OFFLINE=1 \
    NEXUS_EMBEDDING_PROVIDER=fastembed \
    NEXUS_EMBEDDING_CACHE_DIR=/models/fastembed

# PostgreSQL over the internet: the server's certificate chain AND its host name are verified.
# The database driver (asyncpg) takes the mode from the URL's `ssl` parameter (not `sslmode`) and
# its trusted roots from PGSSLROOTCERT; with `ssl=verify-full` it requires a certificate signed by
# one of them and checks the host name, and it never falls back to an unencrypted connection.
# The roots are Debian's public bundle (package ca-certificates, part of the base image): no
# private authority and nothing provider-specific is added. The build fails if it is missing.
ENV PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt
RUN dpkg-query -W -f '${Status}\n' ca-certificates | grep -q '^install ok installed$' \
 && test -r "$PGSSLROOTCERT" \
 && test "$(grep -c 'BEGIN CERTIFICATE' "$PGSSLROOTCERT")" -ge 50

# The host tells the container which port to listen on (PORT) and has no way to mount a file:
# the model routes arrive as text in ORBYTE_LLM_MODELS_TOML and are written to /tmp at start.
# Before anything connects, the script refuses a database address that is not verify-full, and
# a missing root bundle. It names settings only and never prints a value.
COPY --chmod=0555 <<'SCRIPT' /usr/local/bin/orbyte-cloud-api
#!/bin/sh
set -eu
refuse() {
    echo "orbyte-cloud-api: refusing to start: $1" >&2
    exit 78
}
url="${NEXUS_DATABASE_URL:-}"
[ -n "$url" ] || refuse "NEXUS_DATABASE_URL is not set"
after="${url#*[?&]ssl=verify-full}"
[ "$after" != "$url" ] || refuse "NEXUS_DATABASE_URL must contain ssl=verify-full (full certificate and host name verification)"
case "$after" in
    ""|"&"*) ;;
    *) refuse "NEXUS_DATABASE_URL: the ssl parameter must be exactly verify-full" ;;
esac
case "${url%%[?&]ssl=verify-full*}$after" in
    *[?\&]ssl=*|*[?\&]sslmode=*|*[?\&]sslrootcert=*|*[?\&]sslnegotiation=*|*[?\&]direct_tls=*)
        refuse "NEXUS_DATABASE_URL must not carry a second TLS parameter" ;;
esac
[ -n "${PGSSLROOTCERT:-}" ] || refuse "PGSSLROOTCERT is not set (the trusted certificate authorities)"
[ -r "$PGSSLROOTCERT" ] && grep -q 'BEGIN CERTIFICATE' "$PGSSLROOTCERT" \
    || refuse "the certificate bundle named by PGSSLROOTCERT is missing or empty"
unset url after
export NEXUS_API_HOST=0.0.0.0
export NEXUS_API_PORT="${PORT:-10000}"
if [ -n "${ORBYTE_LLM_MODELS_TOML:-}" ]; then
    umask 077
    printf '%s\n' "$ORBYTE_LLM_MODELS_TOML" > /tmp/orbyte-models.toml
    export NEXUS_LLM_MODELS_FILE=/tmp/orbyte-models.toml
fi
unset ORBYTE_LLM_MODELS_TOML
exec nexus api
SCRIPT

EXPOSE 10000
ENTRYPOINT ["/usr/local/bin/orbyte-cloud-api"]
CMD []
