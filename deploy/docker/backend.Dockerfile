# syntax=docker/dockerfile:1.7
# One image, four roles: the entrypoint selects `api | worker | beat | migrate`.
# Build context: ./backend   (docker build -f deploy/docker/backend.Dockerfile backend)

ARG PYTHON_IMAGE=python:3.12-slim-bookworm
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
LABEL org.opencontainers.image.title="nexus-backend" \
      org.opencontainers.image.description="Nexus AI backend (api/worker/beat/migrate)"

# ORT_DISABLE_TELEMETRY: ONNX Runtime otherwise sends usage telemetry to Microsoft (observed in the
# G2.6 review); Nexus processes make no outbound calls they do not intend.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ORT_DISABLE_TELEMETRY=1 \
    PATH=/opt/venv/bin:$PATH

# The base image's own pip is never used at runtime (the application runs from /opt/venv, which
# has no pip) and carried known vulnerabilities in the G2.5 Trivy scan: remove it.
RUN /usr/local/bin/python3 -m pip uninstall --yes --root-user-action=ignore pip

RUN groupadd --system --gid 10001 nexus \
 && useradd --system --uid 10001 --gid nexus --no-create-home --shell /usr/sbin/nologin nexus

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
# Mount point of the embedding model cache volume (G2.3, ADR-0026). Owned by the runtime user, so
# Docker seeds a fresh named volume with this ownership and the download job can write to it.
# The image itself contains no model.
RUN mkdir /models && chown 10001:10001 /models

# Non-root; compatible with a read-only root filesystem (writable /tmp via tmpfs).
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["nexus"]
CMD ["api"]
