"""Milestone 4.1: the retention policy module (offline)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from nexus.modules.retention import policy
from nexus.tasks.app import WORK_QUEUES

MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0028_retention.py"


def _migration() -> object:
    spec = importlib.util.spec_from_file_location("m0028", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_policy_module_and_the_migration_agree() -> None:
    migration = _migration()
    assert migration.DEFAULTS == policy.DEFAULTS  # type: ignore[attr-defined]
    assert migration.BOUNDS == policy.BOUNDS  # type: ignore[attr-defined]
    assert (
        migration.DELETED_CONVERSATION_GRACE_DAYS  # type: ignore[attr-defined]
        == policy.DELETED_CONVERSATION_GRACE_DAYS
        == 7
    )


def test_the_approved_defaults() -> None:
    assert policy.DEFAULTS == {
        "deleted_document_grace_days": 7,
        "conversation_days": 90,
        "agent_run_days": 90,
        "eval_answer_days": 30,
        "audit_days": 365,
    }
    assert policy.BACKUP_RETENTION_DAYS == 30
    assert policy.API_KEY_DEFAULT_EXPIRY.days == 90
    # Every default lies inside its limits, and audit can never go below a year.
    for name, (low, high) in policy.BOUNDS.items():
        assert low <= policy.DEFAULTS[name] <= high
    assert policy.BOUNDS["audit_days"][0] == 365


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"audit_days": 364}, "between 365"),
        ({"deleted_document_grace_days": 0}, "between 1"),
        ({"conversation_days": True}, "whole number"),
        ({"conversation_days": 30.0}, "whole number"),
        ({"legal_hold": 0}, "unknown retention setting"),
    ],
)
def test_overrides_outside_the_limits_are_refused(values: dict[str, object], message: str) -> None:
    with pytest.raises(policy.RetentionPolicyError, match=message):
        policy.validate_overrides(values)


def test_null_means_the_platform_default() -> None:
    checked = policy.validate_overrides({"conversation_days": None, "audit_days": 400})
    assert checked == {"conversation_days": None, "audit_days": 400}
    assert policy.effective(checked).as_dict() == {**policy.DEFAULTS, "audit_days": 400}


def test_email_pseudonyms_are_keyed_normalized_and_irreversible() -> None:
    first = policy.email_pseudonym("  Alice@Example.ORG ", "secret-one")
    again = policy.email_pseudonym("alice@example.org", "secret-one")
    other_key = policy.email_pseudonym("alice@example.org", "secret-two")
    assert first == again
    assert len(first) == 64
    assert first != other_key  # keyed: a dictionary of e-mails can't be hashed without the key
    assert "alice" not in first


def test_the_retention_queue_is_appended_never_reordered() -> None:
    assert WORK_QUEUES[:6] == (
        "default", "ingest", "agents", "evals", "ingest_bulk", "agents_priority",
    )  # fmt: skip
    assert WORK_QUEUES[6] == "retention"
