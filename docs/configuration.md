# Configuration reference

All application settings are environment variables prefixed `NEXUS_`, parsed and validated at
startup by `nexus.core.config.Settings`; invalid or missing required values stop the process
immediately with a clear error. Secrets are stored as `SecretStr` and never logged.

**Sources, in priority order:**
1. Real environment variables. This is how containers get their settings: compose sets them
   explicitly per service.
2. `backend/.env`, then the repository-root `.env`. Used for host-based development only, and
   resolved relative to the working directory `./backend`.
3. Defaults below.

Generate a local `.env` with random secrets: `python scripts/generate_env.py`. `.env` is
git-ignored and must never be committed.

## Application settings (`Settings`): api, worker, beat

| Variable | Required | Default | Description |
|---|---|---|---|
| `NEXUS_ENV` | no | `local` | `local`, `ci`, `staging`, `production`. Staging/production disable `/docs` and `/openapi.json` and require JSON logs. |
| `NEXUS_SERVICE_NAME` | no | `nexus` | Used as the PostgreSQL `application_name`. |
| `NEXUS_LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |
| `NEXUS_LOG_FORMAT` | no | `json` | `json` (required when deployed) or `console` (local readability). |
| `NEXUS_API_HOST` | no | `127.0.0.1` | Bind address for `nexus api` (`0.0.0.0` in containers). |
| `NEXUS_API_PORT` | no | `8000` | Bind port for `nexus api`. |
| `NEXUS_API_SHUTDOWN_GRACE_SECONDS` | no | `20` | Graceful-shutdown window for in-flight requests on SIGTERM. |
| `NEXUS_READINESS_TIMEOUT_SECONDS` | no | `3.0` | Per-dependency timeout in `/readyz` (checks run concurrently). |
| `NEXUS_DATABASE_URL` | **yes** | — | Runtime DB URL as the least-privileged **`nexus_app`** role. Must use `postgresql+asyncpg://`. Secret. |
| `NEXUS_DATABASE_POOL_SIZE` | no | `10` | SQLAlchemy pool size per process. |
| `NEXUS_DATABASE_MAX_OVERFLOW` | no | `10` | Extra connections allowed above the pool size. |
| `NEXUS_DATABASE_POOL_TIMEOUT_SECONDS` | no | `10.0` | How long to wait for a pooled connection. |
| `NEXUS_DATABASE_STATEMENT_TIMEOUT_MS` | no | `30000` | Per-connection `statement_timeout` (the role also sets 30s server-side). |
| `NEXUS_REDIS_URL` | **yes** | — | Redis for cache, rate limits, locks and pub/sub, e.g. `redis://:pw@host:6379/0`. Secret. |
| `NEXUS_CELERY_BROKER_URL` | **yes** | — | RabbitMQ AMQP URL, e.g. `amqp://user:pw@host:5672//`. Secret. |
| `NEXUS_CELERY_RESULT_BACKEND` | **yes** | — | Celery result backend (Redis, separate DB index), e.g. `redis://:pw@host:6379/1`. Secret. |
| `NEXUS_CELERY_RESULT_EXPIRES_SECONDS` | no | `86400` | Task result retention. |
| `NEXUS_S3_BUCKET` | **yes** | — | Object storage bucket (one per environment; tenants use key prefixes). |
| `NEXUS_S3_REGION` | no | `us-east-1` | S3 region. |
| `NEXUS_S3_ENDPOINT_URL` | no | unset | S3 endpoint. **Unset for AWS S3**; `http://seaweedfs:8333` in compose, `http://localhost:8333` on host. |
| `NEXUS_S3_PUBLIC_ENDPOINT_URL` | no | = endpoint | Endpoint used in **presigned URLs** handed to clients (browsers can't resolve `seaweedfs`). |
| `NEXUS_S3_ACCESS_KEY_ID` | no* | unset | S3 access key. *Set together with the secret, or leave both unset to use the default AWS credential chain (IAM role / IRSA). Secret. |
| `NEXUS_S3_SECRET_ACCESS_KEY` | no* | unset | S3 secret key. Secret. |
| `NEXUS_S3_FORCE_PATH_STYLE` | no | `true` | Path-style addressing (required by most S3-compatible servers). |
| `NEXUS_S3_PRESIGN_TTL_SECONDS` | no | `900` | Default presigned URL lifetime (max 7 days). |

## Migration job settings (`MigrationSettings`): `nexus migrate`

| Variable | Required | Default | Description |
|---|---|---|---|
| `NEXUS_DATABASE_MIGRATION_URL` | **yes** | — | DB URL as the schema-owning **`nexus_owner`** role, `postgresql+asyncpg://`. Secret. Only the migrate job receives it. |
| `NEXUS_LOG_LEVEL` | no | `INFO` | As above. |
| `NEXUS_LOG_FORMAT` | no | `json` | As above. |

CLI option: `nexus migrate --revision <rev> --config <path to alembic.ini>` (defaults `head`,
`alembic.ini`).

## Docker Compose inputs (`.env` at repository root)

Used only for compose interpolation and by the infrastructure containers. They are **not** read by
the application directly.

| Variable | Required | Default | Description |
|---|---|---|---|
| `POSTGRES_SUPERUSER_PASSWORD` | **yes** | — | `postgres` superuser (bootstrap only; never used by the app). |
| `NEXUS_DB_OWNER_PASSWORD` | **yes** | — | Password for `nexus_owner` (set by `deploy/postgres/bootstrap.sql`). |
| `NEXUS_DB_APP_PASSWORD` | **yes** | — | Password for `nexus_app`. |
| `REDIS_PASSWORD` | **yes** | — | Redis `requirepass`. |
| `RABBITMQ_PASSWORD` | **yes** | — | RabbitMQ user `nexus`. |
| `S3_ADMIN_ACCESS_KEY` / `S3_ADMIN_SECRET_KEY` | **yes** | — | SeaweedFS admin identity (bucket-init job only). |
| `S3_APP_ACCESS_KEY` / `S3_APP_SECRET_KEY` | **yes** | — | SeaweedFS app identity, scoped to `NEXUS_S3_BUCKET` (Read/Write/List/Tagging). |
| `NEXUS_S3_BUCKET` | no | `nexus-local` | Bucket created by `seaweedfs-init` and used by the app. |
| `NEXUS_CONTAINER_ENV` | no | `local` | `NEXUS_ENV` inside containers. |
| `NEXUS_CONTAINER_LOG_LEVEL` | no | `INFO` | `NEXUS_LOG_LEVEL` inside containers (containers always log JSON). |
| `NEXUS_IMAGE_TAG` | no | `dev` | Tag for the built `nexus-backend` image. |
| `NEXUS_WORKER_CONCURRENCY` | no | `4` | Celery prefork processes in the `worker` container. |
| `NEXUS_HOST_API_PORT` | no | `8080` | Host port → api:8000. |
| `NEXUS_HOST_POSTGRES_PORT` | no | `5432` | Host port → postgres:5432. |
| `NEXUS_HOST_REDIS_PORT` | no | `6379` | Host port → redis:6379. |
| `NEXUS_HOST_AMQP_PORT` | no | `5672` | Host port → rabbitmq:5672. |
| `NEXUS_HOST_RABBITMQ_UI_PORT` | no | `15672` | Host port → RabbitMQ management UI. |
| `NEXUS_HOST_S3_PORT` | no | `8333` | Host port → SeaweedFS S3 gateway (also used for presigned URLs). |

**Password constraints:** values are embedded in connection URLs, `PGOPTIONS` and JSON. Use
URL-safe characters only (letters, digits, `-`, `_`), with no spaces or backslashes. The generator
script complies.

## Test-only variables

| Variable | Description |
|---|---|
| `TESTCONTAINERS_RYUK_DISABLED` | Set to `true` by the integration conftest (the reaper is unreliable on some Docker Desktop setups; fixtures stop containers explicitly). |
