"""Milestone 4.1 final follow-up: the deletion ledger's storage must be an independent failure
domain in staging and production (startup validation), never a silent fallback to the document
storage. Local and CI may reuse the document storage server (development only)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from nexus.core.config import ConfigurationError, ledger_independence_problem
from nexus.core.storage import S3ObjectStorage
from tests.conftest import build_settings

PURGE_URL = "postgresql+asyncpg://nexus_purge:test@localhost:1/nexus"
LEDGER: dict[str, Any] = {
    "purge_database_url": PURGE_URL,
    "retention_ledger_bucket": "nexus-ledger",
    "retention_ledger_endpoint_url": "https://ledger.backup-provider.example",
    "retention_ledger_access_key_id": "ledger-access",
    "retention_ledger_secret_access_key": "ledger-secret",
}
DEPLOYED: dict[str, Any] = {"env": "production", "log_format": "json"}


def _prod(**overrides: Any) -> Any:
    return build_settings(**{**DEPLOYED, "s3_endpoint_url": "https://objects.example", **LEDGER,
                             **overrides})  # fmt: skip


def test_an_independent_ledger_store_is_accepted_in_production() -> None:
    settings = _prod()
    assert ledger_independence_problem(settings) is None
    store = S3ObjectStorage.ledger_from_settings(settings)
    assert store._endpoint_url == "https://ledger.backup-provider.example"


@pytest.mark.parametrize("env", ["staging", "production"])
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        # No silent fallback to the document storage endpoint.
        ({"retention_ledger_endpoint_url": None}, "must be set explicitly"),
        ({"retention_ledger_endpoint_url": ""}, "must be set explicitly"),
        # A separate bucket on the document storage server is not an independent failure domain.
        ({"retention_ledger_endpoint_url": "https://objects.example"}, "not an independent"),
        ({"retention_ledger_endpoint_url": "https://OBJECTS.example:443/"}, "not an independent"),
        (
            {"s3_public_endpoint_url": "https://files.example",
             "retention_ledger_endpoint_url": "https://files.example"},
            "not an independent",
        ),
        ({"retention_ledger_endpoint_url": "http://ledger.example"}, "https"),
        ({"retention_ledger_bucket": "nexus-test"}, "its own bucket"),
        ({"retention_ledger_bucket": None}, "BUCKET is required"),
        ({"retention_ledger_access_key_id": "test-access"}, "its own credentials"),
    ],
)  # fmt: skip
def test_shared_document_storage_is_rejected_at_startup(
    env: str, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _prod(env=env, **overrides)


def test_documents_on_aws_default_endpoint_refuse_a_ledger_on_the_same_aws_s3_endpoint() -> None:
    with pytest.raises(ValidationError, match="not an independent"):
        _prod(
            s3_endpoint_url=None, s3_region="eu-west-1",
            retention_ledger_endpoint_url="https://s3.eu-west-1.amazonaws.com",
        )  # fmt: skip
    # Another provider (or region) is accepted.
    ok = _prod(s3_endpoint_url=None, s3_region="eu-west-1",
               retention_ledger_endpoint_url="https://s3.eu-central-1.amazonaws.com")  # fmt: skip
    assert ok.retention_ledger_endpoint_url == "https://s3.eu-central-1.amazonaws.com"


def test_ledger_credentials_must_be_set_together() -> None:
    with pytest.raises(ValidationError, match="set together"):
        build_settings(retention_ledger_access_key_id="only-the-key")


def test_processes_without_the_purge_role_are_not_affected_in_production() -> None:
    # The API and the other workers hold no ledger settings and no purge role.
    settings = build_settings(**DEPLOYED, s3_endpoint_url="https://objects.example")
    assert settings.retention_ledger_bucket is None


def test_local_development_may_share_the_storage_server() -> None:
    local = build_settings(**{**LEDGER, "env": "local", "retention_ledger_endpoint_url": None})
    store = S3ObjectStorage.ledger_from_settings(local)
    assert store._endpoint_url == local.s3_endpoint_url  # one storage server, development only


def test_ledger_from_settings_refuses_a_deployed_configuration_built_without_validation() -> None:
    # Defence in depth: even settings that bypassed validation are checked again at runtime.
    settings = _prod().model_copy(
        update={"retention_ledger_endpoint_url": "https://objects.example"}
    )
    with pytest.raises(ConfigurationError, match="not an independent"):
        S3ObjectStorage.ledger_from_settings(settings)
