from __future__ import annotations

from typing import Any

import pytest

from nexus.core.config import Settings

# Dummy, clearly-fake values for unit tests. No real secrets anywhere in the repository.
BASE_TEST_ENV: dict[str, Any] = {
    "env": "ci",
    "log_format": "console",
    "database_url": "postgresql+asyncpg://nexus_app:test@localhost:1/nexus",
    "redis_url": "redis://localhost:1/0",
    "celery_broker_url": "amqp://guest:guest@localhost:1//",
    "celery_result_backend": "redis://localhost:1/1",
    "s3_bucket": "nexus-test",
    "s3_endpoint_url": "http://localhost:1",
    "s3_access_key_id": "test-access",
    "s3_secret_access_key": "test-secret",
}


def build_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**BASE_TEST_ENV, **overrides})


@pytest.fixture
def settings() -> Settings:
    return build_settings()
