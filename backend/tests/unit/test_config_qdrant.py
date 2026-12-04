"""Qdrant settings, secret hygiene and process-role guards (P0a; ADR-0022): U1, U2, U5."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from nexus.core.config import ConfigurationError, QdrantAccess
from tests.conftest import build_settings

KEY = "qdrant-test-key-" + "x" * 16  # clearly fake, >= 16 bytes


def qdrant(**overrides: Any) -> dict[str, Any]:
    return {
        "qdrant_url": "http://qdrant:6333",
        "qdrant_api_key": KEY,
        "qdrant_access": "read_only",
        **overrides,
    }


# ------------------------------------------------------------------------------------- U1


def test_unset_by_default() -> None:
    s = build_settings()
    assert s.qdrant_url is None
    assert s.qdrant_api_key is None
    assert s.qdrant_access is None


def test_valid_local_configuration() -> None:
    s = build_settings(**qdrant())
    assert s.qdrant_access is QdrantAccess.READ_ONLY
    assert s.qdrant_timeout_seconds == 5


@pytest.mark.parametrize("missing", ["qdrant_api_key", "qdrant_access"])
def test_url_requires_key_and_access(missing: str) -> None:
    with pytest.raises(ValidationError, match="requires NEXUS_QDRANT_API_KEY and"):
        build_settings(**qdrant(**{missing: None}))


@pytest.mark.parametrize("orphan", [{"qdrant_api_key": KEY}, {"qdrant_access": "admin"}])
def test_key_or_access_without_url_is_rejected(orphan: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="require NEXUS_QDRANT_URL"):
        build_settings(**orphan)


@pytest.mark.parametrize(
    "url",
    [
        "qdrant:6333",
        "ftp://qdrant:6333",
        "http://user:pass@qdrant:6333",
        "http://qdrant:6333/prefix",
        "http://qdrant:6333?api-key=x",
        "grpc://qdrant:6334",
    ],
)
def test_malformed_urls_are_rejected(url: str) -> None:
    with pytest.raises(ValidationError, match="http\\(s\\)://host"):
        build_settings(**qdrant(qdrant_url=url))


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_environments_require_https(env: str) -> None:
    with pytest.raises(ValidationError, match="https in staging/production"):
        build_settings(env=env, log_format="json", **qdrant())
    s = build_settings(env=env, log_format="json", **qdrant(qdrant_url="https://qdrant:6333"))
    assert s.qdrant_url == "https://qdrant:6333"


@pytest.mark.parametrize("env", ["local", "ci"])
def test_http_allowed_on_local_and_ci(env: str) -> None:
    assert build_settings(env=env, **qdrant()).qdrant_url == "http://qdrant:6333"


def test_short_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 16 bytes"):
        build_settings(**qdrant(qdrant_api_key="__GENERATE__"))


def test_unknown_access_role_is_rejected() -> None:
    with pytest.raises(ValidationError):
        build_settings(**qdrant(qdrant_access="superuser"))


# ------------------------------------------------------------------------------------- U2


def test_key_never_rendered() -> None:
    s = build_settings(**qdrant())
    assert KEY not in repr(s)
    assert KEY not in str(s)
    assert KEY not in str(s.model_dump())
    assert KEY not in s.model_dump_json()


def test_validation_errors_never_echo_the_key() -> None:
    for bad in (
        qdrant(qdrant_url="http://qdrant:6333/x"),
        qdrant(env="production", log_format="json"),
        qdrant(qdrant_access=None),
    ):
        with pytest.raises(ValidationError) as info:
            build_settings(**bad)
        assert KEY not in str(info.value)


def test_short_key_error_never_echoes_the_key() -> None:
    short = "short-secret-1"
    with pytest.raises(ValidationError) as info:
        build_settings(**qdrant(qdrant_api_key=short))
    assert short not in str(info.value)


# ------------------------------------------------------------------------------------- U5


def test_guard_passes_when_qdrant_unconfigured() -> None:
    s = build_settings()
    s.require_qdrant_access(QdrantAccess.READ_ONLY, process="api")
    s.require_qdrant_access(QdrantAccess.ADMIN, process="worker")


def test_guard_accepts_matching_roles() -> None:
    build_settings(**qdrant()).require_qdrant_access(QdrantAccess.READ_ONLY, process="api")
    build_settings(**qdrant(qdrant_access="admin")).require_qdrant_access(
        QdrantAccess.ADMIN, process="worker"
    )


def test_guard_refuses_admin_in_api_and_read_only_in_worker() -> None:
    with pytest.raises(ConfigurationError, match="'admin', but the api process requires"):
        build_settings(**qdrant(qdrant_access="admin")).require_qdrant_access(
            QdrantAccess.READ_ONLY, process="api"
        )
    with pytest.raises(ConfigurationError, match="'read_only', but the worker process requires"):
        build_settings(**qdrant()).require_qdrant_access(QdrantAccess.ADMIN, process="worker")


def test_api_refuses_to_start_with_admin_access() -> None:
    from nexus.main import create_app

    with pytest.raises(ConfigurationError) as info:
        create_app(build_settings(**qdrant(qdrant_access="admin")))
    assert KEY not in str(info.value)
    create_app(build_settings(**qdrant()))  # read_only: accepted (no I/O until startup)


def test_worker_refuses_to_start_with_read_only_access(monkeypatch: pytest.MonkeyPatch) -> None:
    import nexus.core.config as config_module
    import nexus.worker as worker_module
    from nexus import cli

    def must_not_start() -> None:
        raise AssertionError("Celery must not start with the wrong Qdrant role")

    monkeypatch.setattr(config_module, "get_settings", lambda: build_settings(**qdrant()))
    monkeypatch.setattr(worker_module, "get_celery_app", must_not_start)
    with pytest.raises(ConfigurationError, match="worker process requires 'admin'"):
        cli._run_celery("worker", [])


def test_beat_is_not_subject_to_the_worker_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    import nexus.core.config as config_module
    import nexus.worker as worker_module
    from nexus import cli

    started: list[list[str]] = []

    class FakeApp:
        def start(self, argv: list[str]) -> None:
            started.append(argv)

    monkeypatch.setattr(config_module, "get_settings", build_settings)
    monkeypatch.setattr(worker_module, "get_celery_app", FakeApp)
    cli._run_celery("beat", [])
    assert started
    assert started[0][0] == "beat"
