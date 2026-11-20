# Nexus AI

Enterprise AI Operations & Workflow Platform: a multi-tenant platform for RAG, a multi-provider
LLM gateway, durable LangGraph agents, MCP tools, guardrails with human approval, evaluation and
observability.

> **Status: Milestone M0 (Foundations) complete.** The platform skeleton is in place: API shell,
> worker, database roles and migrations, object storage, health probes, CI. Product features start
> in M1. See [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) for the architecture and
> roadmap, and [docs/adr/](docs/adr/) for the key decisions.

## Repository layout

```
backend/                 Python 3.12 backend (FastAPI + Celery), managed with uv
  src/nexus/
    cli.py               single entrypoint: nexus api | worker | beat | migrate
    main.py              FastAPI app factory (no migrations on startup)
    worker.py            Celery app: RabbitMQ broker, Redis results, dead-letter queues
    api/                 HTTP adapters: health probes, error handling, request context, /v1
    tasks/               Celery task adapters (async_task bridge, system tasks)
    modules/             bounded contexts (identity, knowledge, gateway, ...) from M1 on
    core/                shared kernel: config, logging, db, health, async runner, storage, DI
  migrations/            Alembic (async), run as nexus_owner
  tests/unit             fast, no Docker
  tests/integration      Testcontainers: Postgres+pgvector, Redis, RabbitMQ, SeaweedFS
deploy/
  docker/                backend.Dockerfile (multi-stage, non-root, read-only-rootfs compatible)
  compose/               docker-compose.yml (profiles: infra, app) + SeaweedFS scripts
  postgres/              bootstrap.sql (roles, privileges, extensions) + initdb hook
docs/                    implementation plan, ADRs, configuration reference
scripts/generate_env.py  creates .env with random local secrets
frontend/                Next.js admin console (M8)
evals/datasets/          golden datasets (M7)
```

## Prerequisites

- Docker with Compose v2
- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 dependencies from `backend/uv.lock`)
- Python 3.12 (only needed to run `scripts/generate_env.py` and host-based development)

## Quick start (everything in containers)

```bash
python scripts/generate_env.py   # creates .env with random secrets (git-ignored); use python3 on Linux/macOS

# full stack: infra + migrate (one-off) + api + worker + beat
docker compose -f deploy/compose/docker-compose.yml --env-file .env --profile app up -d --build --wait

curl http://localhost:8080/healthz   # liveness
curl http://localhost:8080/readyz    # readiness: database, redis, broker
```

| Service | URL (host) |
|---|---|
| API (`/docs` in local env) | http://localhost:8080 |
| RabbitMQ management | http://localhost:15672 (user `nexus`, password from `.env`) |
| S3 (SeaweedFS) | http://localhost:8333 |
| PostgreSQL | localhost:5432 (`nexus_app` / `nexus_owner`, passwords from `.env`) |

Stop the stack: `... --profile app down` (keeps data). Delete the data too: `... --profile app
down -v`.

## Host-based development (infra in containers, code on the host)

```bash
docker compose -f deploy/compose/docker-compose.yml --env-file .env --profile infra up -d --wait
cd backend
uv sync                          # creates .venv from the lockfile
uv run nexus migrate             # one-off job (uses NEXUS_DATABASE_MIGRATION_URL)
uv run nexus api                 # http://127.0.0.1:8000
uv run nexus worker --pool=solo  # Windows: prefork is not supported, use solo
```

The backend reads the repository-root `.env`: its `NEXUS_*` values point at `localhost`. Every
variable is documented in [docs/configuration.md](docs/configuration.md).

## Quality checks

From `backend/` (or use the `Makefile` on Linux/macOS: `make check`):

```bash
uv run ruff check . && uv run ruff format --check .   # lint + format
uv run mypy                                           # strict typing (src + tests)
uv run lint-imports                                   # module-boundary contracts
uv run pytest tests/unit                              # unit tests (no Docker)
uv run pytest tests/integration -m integration        # integration tests (Docker required)
```

Pre-commit (ruff, mypy, import-linter, gitleaks, hygiene):

```bash
uv run --project backend pre-commit install
uv run --project backend pre-commit run --all-files
```

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the following on every push and PR:
- lint, unit tests and integration tests;
- an image build with a Trivy scan;
- a compose smoke test (bring up the `app` profile, check `/readyz`, round-trip a Celery ping).
