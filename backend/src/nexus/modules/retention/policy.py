"""The approved retention policy (Milestone 4.1) and the platform limits for workspace choices.

The defaults are the product owner's approved values. The limits are enforced twice: here (clear
API errors) and by CHECK constraints in migration 0028 (the database refuses anything else, whatever
the caller). ``tests/unit/test_retention_policy.py`` asserts that this module and the migration
agree.

What is NOT workspace-configurable: legal holds (operators only), backup retention (the whole
database) and the API-key default expiry.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

# Days, per class. Keys are the column names of tenant_retention_settings.
DEFAULTS: Final[dict[str, int]] = {
    "deleted_document_grace_days": 7,
    "conversation_days": 90,
    "agent_run_days": 90,
    "eval_answer_days": 30,
    "audit_days": 365,
}
# Platform limits (inclusive). Audit can't go below 365 days (security evidence); a deleted document
# always gets at least one day before it can be purged (an undo window for operators).
BOUNDS: Final[dict[str, tuple[int, int]]] = {
    "deleted_document_grace_days": (1, 30),
    "conversation_days": (7, 730),
    "agent_run_days": (7, 730),
    "eval_answer_days": (1, 365),
    "audit_days": (365, 2555),
}
RETENTION_CLASSES: Final = tuple(DEFAULTS)

# Platform-only values.
BACKUP_RETENTION_DAYS: Final = 30
# Closure decision A.2: a conversation its user deleted is purged 7 days later.
DELETED_CONVERSATION_GRACE_DAYS: Final = 7
API_KEY_DEFAULT_EXPIRY: Final = timedelta(days=90)

# The audit pseudonym of a failed sign-in's e-mail: HMAC-SHA-256 under a key derived from the CSRF
# secret with a fixed label (domain separation: the derived key is used for nothing else). Rotating
# the CSRF secret changes future pseudonyms; past rows keep theirs.
_PSEUDONYM_LABEL: Final = b"nexus/audit-email-pseudonym/v1"


class RetentionPolicyError(ValueError):
    """A retention setting outside the platform limits (or not a setting at all)."""


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    deleted_document_grace_days: int
    conversation_days: int
    agent_run_days: int
    eval_answer_days: int
    audit_days: int

    def as_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in RETENTION_CLASSES}


def validate_overrides(values: dict[str, object]) -> dict[str, int | None]:
    """Check a workspace's overrides. ``None`` means "the platform default"."""
    unknown = set(values) - set(RETENTION_CLASSES)
    if unknown:
        raise RetentionPolicyError(f"unknown retention setting: {sorted(unknown)[0]}")
    checked: dict[str, int | None] = {}
    for name, value in values.items():
        if value is None:
            checked[name] = None
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise RetentionPolicyError(f"{name} must be a whole number of days")
        low, high = BOUNDS[name]
        if not low <= value <= high:
            raise RetentionPolicyError(f"{name} must be between {low} and {high} days")
        checked[name] = value
    return checked


def effective(overrides: dict[str, int | None]) -> EffectivePolicy:
    return EffectivePolicy(
        **{name: overrides.get(name) or DEFAULTS[name] for name in RETENTION_CLASSES}
    )


def email_pseudonym(email: str, csrf_secret: str) -> str:
    """The keyed fingerprint of a normalized e-mail address, for audit rows. Nothing else of the
    address is kept, not even its domain (closure decision A.6)."""
    normalized = email.strip().lower()
    key = hmac.new(csrf_secret.encode(), _PSEUDONYM_LABEL, hashlib.sha256).digest()
    return hmac.new(key, normalized.encode(), hashlib.sha256).hexdigest()
