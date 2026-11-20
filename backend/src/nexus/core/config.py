"""Centralized, typed configuration.

All configuration comes from environment variables prefixed ``NEXUS_`` (12-factor; K8s-compatible).
Every variable is documented in ``docs/configuration.md``. Secrets are ``SecretStr`` so they are
never rendered in logs, reprs or error messages.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Optional dotenv files for host-based development, relative to the working directory (./backend):
# the repository-root .env first, then backend/.env (later files win). Real environment variables
# always take precedence. Containers have no .env file; compose injects variables explicitly.
ENV_FILES = ("../.env", ".env")


class Environment(StrEnum):
    LOCAL = "local"
    CI = "ci"
    STAGING = "staging"
    PRODUCTION = "production"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


PositiveInt = Annotated[int, Field(gt=0)]
PositiveFloat = Annotated[float, Field(gt=0)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # --- runtime
    env: Environment = Environment.LOCAL
    service_name: str = "nexus"
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    log_format: LogFormat = LogFormat.JSON

    # --- HTTP API
    api_host: str = "127.0.0.1"
    api_port: Annotated[int, Field(gt=0, lt=65536)] = 8000
    api_shutdown_grace_seconds: PositiveInt = 20
    readiness_timeout_seconds: PositiveFloat = 3.0

    # --- PostgreSQL
    # Runtime connections use the least-privileged `nexus_app` role.
    database_url: SecretStr
    database_pool_size: PositiveInt = 10
    database_max_overflow: Annotated[int, Field(ge=0)] = 10
    database_pool_timeout_seconds: PositiveFloat = 10.0
    database_statement_timeout_ms: PositiveInt = 30_000

    # --- Redis (cache, rate limiting, locks, pub/sub, Celery result backend)
    redis_url: SecretStr

    # --- Celery / RabbitMQ
    celery_broker_url: SecretStr
    celery_result_backend: SecretStr
    celery_result_expires_seconds: PositiveInt = 86_400

    # --- Object storage (S3-compatible; MinIO in local dev)
    s3_bucket: str
    s3_region: str = "us-east-1"
    # Unset for AWS S3 (default endpoint). Set to MinIO's URL in dev.
    s3_endpoint_url: str | None = None
    # Endpoint used when generating presigned URLs for clients (e.g. http://localhost:9000 when the
    # app reaches MinIO at http://minio:9000 inside Docker). Defaults to s3_endpoint_url.
    s3_public_endpoint_url: str | None = None
    # Unset to use the default AWS credential chain (IAM role / IRSA / instance profile).
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_force_path_style: bool = True
    s3_presign_ttl_seconds: Annotated[int, Field(gt=0, le=604_800)] = 900

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if (self.s3_access_key_id is None) != (self.s3_secret_access_key is None):
            msg = "NEXUS_S3_ACCESS_KEY_ID and NEXUS_S3_SECRET_ACCESS_KEY must be set together"
            raise ValueError(msg)
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("NEXUS_DATABASE_URL must use the postgresql+asyncpg:// driver")
        if self.is_deployed and self.log_format is not LogFormat.JSON:
            raise ValueError("NEXUS_LOG_FORMAT must be 'json' in staging/production")
        return self

    @property
    def is_deployed(self) -> bool:
        return self.env in {Environment.STAGING, Environment.PRODUCTION}


class MigrationSettings(BaseSettings):
    """Minimal settings for the `migrate` job: it needs only the owner-role database URL, not
    Redis/broker/storage configuration."""

    model_config = SettingsConfigDict(
        env_prefix="NEXUS_", env_file=ENV_FILES, env_file_encoding="utf-8", extra="ignore"
    )

    database_migration_url: SecretStr
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    log_format: LogFormat = LogFormat.JSON

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if not self.database_migration_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError(
                "NEXUS_DATABASE_MIGRATION_URL must use the postgresql+asyncpg:// driver"
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton (read once from the environment)."""
    return Settings()  # required fields come from the environment
