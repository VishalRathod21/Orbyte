# ADR-0010: Environment-based configuration, one image with four roles, compose profiles

- **Status:** Accepted (implemented in M0)
- **Date:** 2026-11-21

## Context
The platform must run identically on a laptop, in CI, under Docker Compose and, later, on
Kubernetes, without code changes or committed secrets, and without starting services a task does
not need.

## Decision
- **Configuration:**
  - Typed `pydantic-settings` (`nexus.core.config.Settings`), all variables prefixed `NEXUS_`.
  - Secrets are `SecretStr`, so they never appear in reprs or logs. Settings are immutable and
    validated at startup (fail fast), e.g. the asyncpg driver is required and S3 credentials must
    be paired.
  - Deployed environments must use JSON logs.
  - All variables are documented in `docs/configuration.md`.
- **Secrets for local dev** are generated per checkout by `scripts/generate_env.py`. Nothing
  secret is committed, and gitleaks runs in pre-commit and CI.
- **One image, four roles:** `nexus api | worker | beat | migrate`.
  - The image is multi-stage, built strictly from `uv.lock`, non-root (uid 10001), and compatible
    with a read-only root filesystem (writable `/tmp` only).
  - `/healthz` is liveness and never checks dependencies. `/readyz` checks DB, Redis and the
    broker concurrently, each with a timeout, and returns 503 when not ready.
  - SIGTERM triggers a graceful shutdown (uvicorn grace period; Celery warm shutdown).
  - Logs are JSON on stdout, carrying the request ID.
- **Compose profiles:** `infra` (postgres, redis, rabbitmq, seaweedfs + bucket init) and `app`
  (infra + migrate + api + worker + beat).
  - Every host port binds to `127.0.0.1` and is configurable.
  - Container settings use dedicated `NEXUS_CONTAINER_*` inputs, so the host-run `NEXUS_*` values
    in `.env` never leak into containers.
- **Dependency injection:**
  - A `Container` composition root is built in the API lifespan or per worker loop.
  - FastAPI dependencies supply it to routers, and `create_app(container_factory=...)` lets tests
    inject fakes.

## Consequences
- The same artifact runs everywhere, and Kubernetes adoption mainly adds manifests.
- Running the backend on the host and in containers can share one `.env` file.

## Alternatives considered
- **Config files per environment:** rejected (they drift, and secrets end up in files).
- **A separate image per role:** rejected (more builds, version skew).
