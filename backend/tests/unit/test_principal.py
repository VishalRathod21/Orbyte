from __future__ import annotations

import dataclasses
import uuid

import pytest

from nexus.core.security.permissions import (
    ALL_PERMISSIONS,
    API_KEY_FORBIDDEN_PERMISSIONS,
    SYSTEM_ROLE_RANKS,
)
from nexus.core.security.principal import AuthMethod, Principal, PrincipalError
from nexus.core.tenancy import ActorType

DEVELOPER_PERMS = frozenset({"tenant:read", "members:read", "roles:read", "apikeys:manage",
                             "documents:read", "documents:write", "agents:run"})  # fmt: skip


def user_principal(**overrides: object) -> Principal:
    args: dict[str, object] = {
        "tenant_id": uuid.uuid4(), "user_id": uuid.uuid4(), "membership_id": uuid.uuid4(),
        "session_id": uuid.uuid4(), "role": "admin", "role_rank": 80,
        "role_permissions": {"tenant:read", "members:manage", "audit:read"},
    }  # fmt: skip
    args.update(overrides)
    return Principal.for_user_session(**args)  # type: ignore[arg-type]


def test_user_session_principal() -> None:
    p = user_principal()
    assert p.auth_method is AuthMethod.USER_SESSION
    assert p.has("members:manage")
    assert p.has_all("tenant:read", "audit:read")
    assert not p.has("billing:read")
    ctx = p.tenant_context()
    assert (ctx.tenant_id, ctx.user_id, ctx.actor_type) == (p.tenant_id, p.user_id, ActorType.USER)
    assert (p.actor_type, p.actor_id) == (ActorType.USER, p.user_id)


def test_principal_is_immutable() -> None:
    p = user_principal()
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.permissions = frozenset(ALL_PERMISSIONS)  # type: ignore[misc]
    assert isinstance(p.permissions, frozenset)


@pytest.mark.parametrize("missing", ["user_id", "membership_id", "session_id"])
def test_user_session_requires_full_identity(missing: str) -> None:
    with pytest.raises(PrincipalError):
        user_principal(**{missing: None})


def test_ids_must_be_uuid_objects_not_strings() -> None:
    with pytest.raises(PrincipalError):
        user_principal(tenant_id=str(uuid.uuid4()))


def test_unknown_permissions_refused() -> None:
    with pytest.raises(PrincipalError, match="unknown permissions"):
        user_principal(role_permissions={"tenant:read", "superuser:all"})


def test_direct_construction_requires_frozenset_and_rejects_mixed_identity() -> None:
    with pytest.raises(PrincipalError, match="frozenset"):
        Principal(auth_method=AuthMethod.USER_SESSION, tenant_id=uuid.uuid4(), role="viewer",
                  role_rank=10, permissions={"tenant:read"},  # type: ignore[arg-type]
                  user_id=uuid.uuid4(), membership_id=uuid.uuid4(),
                  session_id=uuid.uuid4())  # fmt: skip
    with pytest.raises(PrincipalError, match="api_key_id"):
        Principal(auth_method=AuthMethod.USER_SESSION, tenant_id=uuid.uuid4(), role="viewer",
                  role_rank=10, permissions=frozenset(), user_id=uuid.uuid4(),
                  membership_id=uuid.uuid4(), session_id=uuid.uuid4(),
                  api_key_id=uuid.uuid4())  # fmt: skip


# ---------------------------------------------------------------- API keys


def test_api_key_principal_drops_forbidden_permissions() -> None:
    p = Principal.for_api_key(tenant_id=uuid.uuid4(), api_key_id=uuid.uuid4(), role="developer",
                              role_rank=60, role_permissions=DEVELOPER_PERMS)  # fmt: skip
    assert p.is_api_key
    assert not p.has("apikeys:manage")  # developer role has it, the key never does
    assert p.permissions == DEVELOPER_PERMS - API_KEY_FORBIDDEN_PERMISSIONS
    ctx = p.tenant_context()
    assert (ctx.user_id, ctx.actor_type) == (None, ActorType.API_KEY)
    assert p.actor_id == p.api_key_id


@pytest.mark.parametrize("role", ["owner", "admin", "approver"])
def test_api_key_principal_role_restricted(role: str) -> None:
    with pytest.raises(PrincipalError, match="developer, member or viewer"):
        Principal.for_api_key(tenant_id=uuid.uuid4(), api_key_id=uuid.uuid4(), role=role,
                              role_rank=SYSTEM_ROLE_RANKS[role],
                              role_permissions={"tenant:read"})  # fmt: skip


@pytest.mark.parametrize("forbidden", sorted(API_KEY_FORBIDDEN_PERMISSIONS))
def test_api_key_principal_cannot_be_built_with_forbidden_permission(forbidden: str) -> None:
    with pytest.raises(PrincipalError, match="cannot hold"):
        Principal(auth_method=AuthMethod.API_KEY, tenant_id=uuid.uuid4(), role="developer",
                  role_rank=60, permissions=frozenset({forbidden}),
                  api_key_id=uuid.uuid4())  # fmt: skip


def test_api_key_principal_has_no_user_identity() -> None:
    with pytest.raises(PrincipalError, match="no user"):
        Principal(auth_method=AuthMethod.API_KEY, tenant_id=uuid.uuid4(), role="viewer",
                  role_rank=10, permissions=frozenset(), api_key_id=uuid.uuid4(),
                  user_id=uuid.uuid4())  # fmt: skip


def test_catalog_invariants() -> None:
    assert API_KEY_FORBIDDEN_PERMISSIONS <= ALL_PERMISSIONS
    assert all(":" in p for p in ALL_PERMISSIONS)
