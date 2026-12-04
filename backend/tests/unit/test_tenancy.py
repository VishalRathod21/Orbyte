"""Tenancy types and lookups: validation that needs no database."""

from __future__ import annotations

import hashlib
import uuid

import pytest

from nexus.core.tenancy import (
    PURPOSE_ACTORS,
    ActorType,
    InvalidPreauthValueError,
    PreauthLookup,
    PreauthSetting,
    SystemPurpose,
    TenantContext,
    VerifiedCredential,
    _issue_verified_credential,
)


def test_tenant_context_requires_uuid_objects_not_strings() -> None:
    tid = uuid.uuid4()
    with pytest.raises(TypeError, match=r"uuid\.UUID"):
        TenantContext(tenant_id=str(tid), user_id=uuid.uuid4())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        TenantContext(tenant_id=tid, user_id="not-a-uuid")  # type: ignore[arg-type]


def test_user_context_requires_user_id() -> None:
    with pytest.raises(ValueError, match="requires user_id"):
        TenantContext(tenant_id=uuid.uuid4())
    task_ctx = TenantContext(
        tenant_id=uuid.uuid4(),
        actor_type=ActorType.TASK,
        purpose=SystemPurpose.TASK_TENANT_DIAGNOSTIC,
    )
    assert task_ctx.user_id is None
    assert task_ctx.is_elevated


# One valid purpose per elevated actor type (PURPOSE_ACTORS, ADR-0018).
VALID_PURPOSE = {
    ActorType.SYSTEM: SystemPurpose.AUTH_LOGOUT,
    ActorType.TASK: SystemPurpose.TASK_TENANT_DIAGNOSTIC,
    ActorType.OPERATOR: SystemPurpose.OPERATOR_SESSION_REVOCATION,
}


@pytest.mark.parametrize("actor", [ActorType.SYSTEM, ActorType.TASK, ActorType.OPERATOR])
def test_elevated_context_requires_an_approved_purpose(actor: ActorType) -> None:
    tid = uuid.uuid4()
    with pytest.raises(ValueError, match="approved SystemPurpose"):
        TenantContext(tenant_id=tid, actor_type=actor)
    with pytest.raises(ValueError, match="approved SystemPurpose"):
        TenantContext(tenant_id=tid, actor_type=actor, purpose="auth.refresh")  # type: ignore[arg-type]
    # An elevated context can never borrow a user's authority.
    with pytest.raises(ValueError, match="never carries a user_id"):
        TenantContext(
            tenant_id=tid, user_id=uuid.uuid4(), actor_type=actor,
            purpose=VALID_PURPOSE[actor],
        )  # fmt: skip
    ok = TenantContext(tenant_id=tid, actor_type=actor, purpose=VALID_PURPOSE[actor])
    assert ok.is_elevated
    assert ok.user_id is None


def test_non_elevated_contexts_reject_purpose_and_mismatched_user() -> None:
    tid = uuid.uuid4()
    with pytest.raises(ValueError, match=r"elevated .* only"):
        TenantContext(tenant_id=tid, user_id=uuid.uuid4(), purpose=SystemPurpose.AUTH_REFRESH)
    with pytest.raises(ValueError, match=r"elevated .* only"):
        TenantContext(
            tenant_id=tid, actor_type=ActorType.API_KEY, purpose=SystemPurpose.AUTH_REFRESH
        )
    with pytest.raises(ValueError, match="API-key context has no user_id"):
        TenantContext(tenant_id=tid, user_id=uuid.uuid4(), actor_type=ActorType.API_KEY)
    with pytest.raises(TypeError, match="ActorType"):
        TenantContext(tenant_id=tid, user_id=uuid.uuid4(), actor_type="system")  # type: ignore[arg-type]
    assert not TenantContext(tenant_id=tid, user_id=uuid.uuid4()).is_elevated
    assert not TenantContext(tenant_id=tid, actor_type=ActorType.API_KEY).is_elevated


def test_only_the_reviewed_purposes_exist() -> None:
    # Adding a purpose widens the elevated surface: it must come with a security review
    # (ADR-0015; the two step-8 purposes are reviewed in ADR-0018, the G2.2 one in ADR-0025).
    assert {p.value for p in SystemPurpose} == {
        "auth.refresh",
        "auth.logout",
        "auth.csrf_failure_audit",
        "task.tenant_diagnostic",
        "operator.session_revocation",
        "task.document_ingestion",
        # G3.5 follow-up: the shadow judge, reviewed in ADR-0040.
        "task.security_screening",
        # Phase 5: agent runs, reviewed in ADR-0044.
        "task.agent_run",
        # Phase 8: evaluations, reviewed in ADR-0047.
        "task.evaluation",
        # Milestone 4.1: retention purges, on the purge role's engine only (never a tenant
        # task); reviewed in docs/reports/milestone-4-1/02-security-model.md.
        "task.retention_purge",
        # Milestone 5: the durable schedule and recovery scan (platform context; only the 0029
        # functions), and the reconciler's per-workspace decision (never a tenant task). For
        # review in docs/reports/milestone-5/README.md.
        "system.dispatch",
        "task.recovery",
    }
    assert set(PURPOSE_ACTORS) == set(SystemPurpose)  # every purpose is bound to one actor


@pytest.mark.parametrize("purpose", list(SystemPurpose))
@pytest.mark.parametrize("actor", [ActorType.SYSTEM, ActorType.TASK, ActorType.OPERATOR])
def test_purposes_are_bound_to_their_actor_type(actor: ActorType, purpose: SystemPurpose) -> None:
    tid = uuid.uuid4()
    if PURPOSE_ACTORS[purpose] is actor:
        assert TenantContext(tenant_id=tid, actor_type=actor, purpose=purpose).is_elevated
    else:
        with pytest.raises(ValueError, match="not valid for"):
            TenantContext(tenant_id=tid, actor_type=actor, purpose=purpose)


def test_verified_credential_cannot_be_forged() -> None:
    with pytest.raises(PermissionError):
        VerifiedCredential(uuid.uuid4())
    with pytest.raises(PermissionError):
        VerifiedCredential(uuid.uuid4(), _proof=object())
    cred = _issue_verified_credential(uuid.uuid4())
    assert isinstance(cred, VerifiedCredential)


def test_membership_lookup_requires_verified_credential() -> None:
    with pytest.raises(TypeError):
        PreauthLookup.user_memberships(uuid.uuid4())  # type: ignore[arg-type]
    user_id = uuid.uuid4()
    lookup = PreauthLookup.user_memberships(_issue_verified_credential(user_id))
    assert lookup.setting is PreauthSetting.USER_ID
    assert lookup.value == str(user_id)


def test_login_email_is_normalized() -> None:
    lookup = PreauthLookup.login_email("  Alice@Example.COM ")
    assert lookup.setting is PreauthSetting.EMAIL
    assert lookup.value == "alice@example.com"


@pytest.mark.parametrize("email", ["", "   ", "no-at-sign", "a@" + "x" * 320])
def test_invalid_login_emails_rejected(email: str) -> None:
    with pytest.raises(InvalidPreauthValueError):
        PreauthLookup.login_email(email)


def test_hash_lookups_require_32_byte_digests() -> None:
    digest = hashlib.sha256(b"token").digest()
    assert PreauthLookup.refresh_token_hash(digest).value == digest.hex()
    assert PreauthLookup.invitation_token_hash(digest).value == digest.hex()
    for bad in (b"", b"short", digest + b"x", digest.hex().encode()):
        with pytest.raises(InvalidPreauthValueError):
            PreauthLookup.refresh_token_hash(bad)


@pytest.mark.parametrize(
    "prefix", ["", "abc", "a" * 13, "abc_def_ghij", "%%%%%%%%%%%%", "' OR 1=1 --"]
)
def test_invalid_api_key_prefixes_rejected(prefix: str) -> None:
    with pytest.raises(InvalidPreauthValueError):
        PreauthLookup.api_key_prefix(prefix)


def test_lookup_repr_redacts_value() -> None:
    lookup = PreauthLookup.login_email("secret.person@example.com")
    assert "secret.person" not in repr(lookup)


def test_preauth_setting_names_are_namespaced() -> None:
    assert {s.guc for s in PreauthSetting} == {
        "app.preauth_email",
        "app.preauth_user_id",
        "app.preauth_refresh_token_hash",
        "app.preauth_api_key_prefix",
        "app.preauth_invitation_token_hash",
    }
