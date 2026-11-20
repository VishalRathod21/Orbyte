from __future__ import annotations

import pytest
from pydantic import ValidationError

from nexus.core.config import Environment, LogFormat, MigrationSettings, Settings
from tests.conftest import BASE_TEST_ENV, build_settings


def test_loads_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in BASE_TEST_ENV.items():
        monkeypatch.setenv(f"NEXUS_{name.upper()}", str(value))
    monkeypatch.setenv("NEXUS_API_PORT", "9123")
    s = Settings(_env_file=None)
    assert s.env is Environment.CI
    assert s.api_port == 9123
    assert s.s3_bucket == "nexus-test"


def test_missing_required_values_fail_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in BASE_TEST_ENV:
        monkeypatch.delenv(f"NEXUS_{name.upper()}", raising=False)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    missing = {e["loc"][0] for e in exc.value.errors()}
    assert {"database_url", "redis_url", "celery_broker_url", "s3_bucket"} <= missing


def test_secrets_are_not_rendered() -> None:
    s = build_settings(database_url="postgresql+asyncpg://nexus_app:sup3r-s3cret@db/nexus")
    assert "sup3r-s3cret" not in repr(s)
    assert "sup3r-s3cret" not in str(s.model_dump())


def test_rejects_non_asyncpg_database_url() -> None:
    with pytest.raises(ValidationError, match="asyncpg"):
        build_settings(database_url="postgresql://u:p@db/nexus")


def test_s3_credentials_must_be_paired() -> None:
    with pytest.raises(ValidationError, match="set together"):
        build_settings(s3_secret_access_key=None)


def test_s3_credentials_may_both_be_absent_for_iam_roles() -> None:
    s = build_settings(s3_access_key_id=None, s3_secret_access_key=None)
    assert s.s3_access_key_id is None


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_envs_require_json_logs(env: str) -> None:
    with pytest.raises(ValidationError, match="json"):
        build_settings(env=env, log_format="console")
    assert build_settings(env=env, log_format="json").log_format is LogFormat.JSON


def test_migration_settings_need_only_the_owner_url(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in BASE_TEST_ENV:
        monkeypatch.delenv(f"NEXUS_{name.upper()}", raising=False)
    monkeypatch.setenv(
        "NEXUS_DATABASE_MIGRATION_URL", "postgresql+asyncpg://nexus_owner:x@db:5432/nexus"
    )
    s = MigrationSettings(_env_file=None)
    assert s.database_migration_url.get_secret_value().startswith("postgresql+asyncpg://")
    assert s.log_format is LogFormat.JSON


def test_migration_settings_reject_sync_driver() -> None:
    with pytest.raises(ValidationError, match="asyncpg"):
        MigrationSettings(_env_file=None, database_migration_url="postgresql://u:p@db/nexus")


def test_settings_are_immutable() -> None:
    s = build_settings()
    with pytest.raises(ValidationError):
        s.api_port = 1  # type: ignore[misc]
