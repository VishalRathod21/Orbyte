"""Tenant-task framework: validation, configuration guards and the enqueue boundary (no broker)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import IntegrityError, OperationalError

import nexus.tasks.tenant  # noqa: F401  (registers nexus.tenant.diagnostic)
from nexus.core.security.authorization import AuthorizationDenied, DenialReason
from nexus.core.security.principal import Principal
from nexus.core.tenancy import SystemPurpose
from nexus.tasks.tenancy import (
    TASK_PURPOSES,
    TenantTaskRejected,
    TransientTaskError,
    _is_transient,
    enqueue_tenant_task,
    parse_tenant_id,
    tenant_task,
    tenant_task_spec,
)

TENANT = uuid.uuid4()


def _user(permissions: frozenset[str] = frozenset({"tenant:read"})) -> Principal:
    return Principal.for_user_session(
        tenant_id=TENANT, user_id=uuid.uuid4(), membership_id=uuid.uuid4(),
        session_id=uuid.uuid4(), role="viewer", role_rank=10, role_permissions=permissions,
    )  # fmt: skip


def _fake_task(name: str = "nexus.tenant.diagnostic") -> tuple[Any, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def apply_async(kwargs: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        # Phase 4: message headers carry only the trace id, never identity (ADR-0043).
        assert set(headers or {}) <= {"nexus_trace_id"}
        sent.append(kwargs)

    return SimpleNamespace(name=name, apply_async=apply_async), sent


# ---------------------------------------------------------------------------- tenant ids


def test_canonical_tenant_ids_parse() -> None:
    ident = uuid.uuid4()
    assert parse_tenant_id(str(ident)) == ident


@pytest.mark.parametrize(
    "value",
    [None, "", 123, b"x", "not-a-uuid", str(uuid.UUID(int=0)), str(uuid.uuid4()).upper(),
     "{" + str(uuid.uuid4()) + "}", uuid.uuid4().hex, " " + str(uuid.uuid4()),
     "urn:uuid:" + str(uuid.uuid4()), uuid.uuid4()],
)  # fmt: skip
def test_non_canonical_tenant_ids_are_rejected(value: object) -> None:
    with pytest.raises(TenantTaskRejected, match="missing_or_invalid_tenant_id"):
        parse_tenant_id(value)


# ---------------------------------------------------------------------------- configuration


def test_only_task_purposes_are_allowed() -> None:
    # Reviewed task purposes: ADR-0018 (diagnostic), ADR-0025 (document ingestion, G2.2) and
    # ADR-0040 (shadow security screening, G3.5 follow-up) and ADR-0044 (agent runs, Phase 5).
    assert {
        SystemPurpose.TASK_TENANT_DIAGNOSTIC,
        SystemPurpose.TASK_DOCUMENT_INGESTION,
        SystemPurpose.TASK_SECURITY_SCREENING,
        SystemPurpose.TASK_AGENT_RUN,
        SystemPurpose.TASK_EVALUATION,
    } == TASK_PURPOSES
    for purpose in set(SystemPurpose) - TASK_PURPOSES:
        with pytest.raises(ValueError, match="not a reviewed task purpose"):
            tenant_task(name="nexus.tenant.unit.bad", purpose=purpose, enqueue_permission=None)


def test_configuration_errors_fail_at_import() -> None:
    p = SystemPurpose.TASK_TENANT_DIAGNOSTIC
    with pytest.raises(ValueError, match="must start with"):
        tenant_task(name="nexus.system.sneaky", purpose=p, enqueue_permission=None)
    with pytest.raises(ValueError, match="unknown permission"):
        tenant_task(name="nexus.tenant.unit.x", purpose=p, enqueue_permission="tenant:pwn")
    with pytest.raises(ValueError, match="already registered"):
        tenant_task(name="nexus.tenant.diagnostic", purpose=p, enqueue_permission=None)(
            lambda ctx: None  # type: ignore[arg-type,return-value]
        )


def test_transient_classification() -> None:
    assert _is_transient(TransientTaskError())
    assert _is_transient(OperationalError("x", None, Exception()))
    assert _is_transient(RedisConnectionError())
    assert _is_transient(ConnectionRefusedError())
    assert not _is_transient(IntegrityError("x", None, Exception()))
    assert not _is_transient(ValueError())
    assert not _is_transient(TenantTaskRejected("x"))


# ---------------------------------------------------------------------------- enqueue boundary


def test_tenant_id_always_comes_from_the_principal() -> None:
    task, sent = _fake_task()
    enqueue_tenant_task(task, _user(), idempotency_key="k-1")
    assert sent == [{"tenant_id": str(TENANT), "idempotency_key": "k-1"}]


@pytest.mark.parametrize(
    "payload",
    [{"tenant_id": str(uuid.uuid4())}, {"user_id": "x"}, {"purpose": "auth.refresh"},
     {"actor_type": "system"}, {"session_id": "x"}, {"Bad-Key": 1}],
)  # fmt: skip
def test_identity_or_context_keys_are_refused(payload: dict[str, Any]) -> None:
    task, sent = _fake_task()
    with pytest.raises(ValueError, match="reserved_or_invalid_payload_key"):
        enqueue_tenant_task(task, _user(), **payload)
    assert sent == []


def test_bad_idempotency_keys_are_refused() -> None:
    task, sent = _fake_task()
    for key in ("", "has space", "x" * 129, "semi;colon"):
        with pytest.raises(ValueError, match="invalid_idempotency_key"):
            enqueue_tenant_task(task, _user(), idempotency_key=key)
    assert sent == []


def test_enqueue_requires_the_tasks_permission() -> None:
    task, sent = _fake_task()
    with pytest.raises(AuthorizationDenied) as info:
        enqueue_tenant_task(task, _user(frozenset()))
    assert info.value.reason is DenialReason.MISSING_PERMISSION
    key = Principal.for_api_key(
        tenant_id=TENANT, api_key_id=uuid.uuid4(), role="viewer", role_rank=10,
        role_permissions=frozenset({"tenant:read"}),
    )  # fmt: skip
    with pytest.raises(AuthorizationDenied) as info:
        enqueue_tenant_task(task, key)  # the diagnostic task doesn't opt in to API keys
    assert info.value.reason is DenialReason.API_KEY_NOT_ALLOWED
    assert sent == []


def test_only_tenant_tasks_with_an_enqueue_permission_can_be_enqueued() -> None:
    task, _ = _fake_task("nexus.system.ping")
    with pytest.raises(TypeError, match="not a tenant task"):
        enqueue_tenant_task(task, _user())

    @tenant_task(
        name="nexus.tenant.unit.internal_only",
        purpose=SystemPurpose.TASK_TENANT_DIAGNOSTIC,
        enqueue_permission=None,
    )
    async def internal(ctx: Any) -> None:  # pragma: no cover - never executed here
        return None

    spec = tenant_task_spec("nexus.tenant.unit.internal_only")
    assert spec is not None
    assert spec.enqueue_permission is None
    task, sent = _fake_task("nexus.tenant.unit.internal_only")
    with pytest.raises(PermissionError, match="cannot be enqueued by a principal"):
        enqueue_tenant_task(task, _user())
    assert sent == []
