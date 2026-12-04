from __future__ import annotations

import secrets
from typing import Any

import pytest

from nexus.core.config import Settings
from nexus.core.security.keys import generate_ed25519_keypair

# Signing material is generated per test session: no key or secret is ever committed.
TEST_JWT_KEYPAIR = generate_ed25519_keypair(kid="test-k1")
TEST_CSRF_SECRET = secrets.token_urlsafe(48)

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
    "csrf_secret": TEST_CSRF_SECRET,
    "jwt_signing_key": TEST_JWT_KEYPAIR.private_key_b64,
    "jwt_key_id": TEST_JWT_KEYPAIR.kid,
}


def build_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**BASE_TEST_ENV, **overrides})


@pytest.fixture
def settings() -> Settings:
    return build_settings()
