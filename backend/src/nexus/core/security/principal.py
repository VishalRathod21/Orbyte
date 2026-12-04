"""Authenticated principal: the immutable, server-resolved identity behind a request.

A principal is only ever built from *server-side* data: the session/API-key row, the membership,
and the role's permissions loaded from the database on every request (decision D4). It is never
built from client input: there is no constructor from headers, JSON or token claims (access tokens
carry no permissions, ADR-0012).

Two kinds exist:
* user session: a user acting through an authenticated session in one tenant;
* API key: a machine credential in one tenant. Its effective permissions are the role's
  permissions minus ``API_KEY_FORBIDDEN_PERMISSIONS``, and its role must be developer, member
  or viewer.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from nexus.core.security.permissions import (
    ALL_PERMISSIONS,
    API_KEY_ALLOWED_ROLES,
    API_KEY_FORBIDDEN_PERMISSIONS,
)
from nexus.core.tenancy import ActorType, TenantContext


class AuthMethod(StrEnum):
    USER_SESSION = "user_session"
    API_KEY = "api_key"


class PrincipalError(ValueError):
    """An attempt to build an inconsistent or over-privileged principal."""


def _require_uuid(value: object, name: str) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise PrincipalError(f"{name} must be a uuid.UUID")
    return value


def _validated_permissions(permissions: frozenset[str] | set[str]) -> frozenset[str]:
    unknown = set(permissions) - ALL_PERMISSIONS
    if unknown:
        # Unknown strings indicate catalog drift or tampering: refuse rather than silently grant.
        raise PrincipalError(f"unknown permissions: {sorted(unknown)}")
    return frozenset(permissions)


@dataclass(frozen=True, slots=True, kw_only=True)
class Principal:
    auth_method: AuthMethod
    tenant_id: uuid.UUID
    role: str
    role_rank: int
    permissions: frozenset[str]
    user_id: uuid.UUID | None = None
    membership_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    api_key_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "tenant_id")
        if not isinstance(self.permissions, frozenset):
            raise PrincipalError("permissions must be a frozenset")
        _validated_permissions(self.permissions)
        if self.auth_method is AuthMethod.USER_SESSION:
            _require_uuid(self.user_id, "user_id")
            _require_uuid(self.membership_id, "membership_id")
            _require_uuid(self.session_id, "session_id")
            if self.api_key_id is not None:
                raise PrincipalError("a user-session principal cannot carry an api_key_id")
        elif self.auth_method is AuthMethod.API_KEY:
            _require_uuid(self.api_key_id, "api_key_id")
            if self.user_id or self.membership_id or self.session_id:
                raise PrincipalError("an API-key principal has no user, membership or session")
            if self.role not in API_KEY_ALLOWED_ROLES:
                raise PrincipalError("API keys may only use the developer, member or viewer roles")
            leaked = self.permissions & API_KEY_FORBIDDEN_PERMISSIONS
            if leaked:
                raise PrincipalError(f"API-key principal cannot hold {sorted(leaked)}")
        else:  # pragma: no cover - exhaustive enum
            raise PrincipalError("unsupported auth method")

    # ------------------------------------------------------------------ factories

    @classmethod
    def for_user_session(
        cls,
        *,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
        session_id: uuid.UUID,
        role: str,
        role_rank: int,
        role_permissions: frozenset[str] | set[str],
    ) -> Self:
        return cls(
            auth_method=AuthMethod.USER_SESSION,
            tenant_id=tenant_id,
            user_id=user_id,
            membership_id=membership_id,
            session_id=session_id,
            role=role,
            role_rank=role_rank,
            permissions=_validated_permissions(role_permissions),
        )

    @classmethod
    def for_api_key(
        cls,
        *,
        tenant_id: uuid.UUID,
        api_key_id: uuid.UUID,
        role: str,
        role_rank: int,
        role_permissions: frozenset[str] | set[str],
    ) -> Self:
        """Effective permissions = role permissions minus the API-key forbidden set."""
        effective = _validated_permissions(role_permissions) - API_KEY_FORBIDDEN_PERMISSIONS
        return cls(
            auth_method=AuthMethod.API_KEY,
            tenant_id=tenant_id,
            api_key_id=api_key_id,
            role=role,
            role_rank=role_rank,
            permissions=effective,
        )

    # ------------------------------------------------------------------ queries

    @property
    def is_api_key(self) -> bool:
        return self.auth_method is AuthMethod.API_KEY

    def has(self, permission: str) -> bool:
        return permission in self.permissions

    def has_all(self, *permissions: str) -> bool:
        return all(p in self.permissions for p in permissions)

    @property
    def actor_type(self) -> ActorType:
        return ActorType.API_KEY if self.is_api_key else ActorType.USER

    @property
    def actor_id(self) -> uuid.UUID:
        """The id recorded as ``audit_log.actor_id``."""
        actor = self.api_key_id if self.is_api_key else self.user_id
        if actor is None:  # unreachable: enforced by __post_init__
            raise PrincipalError("principal has no actor id")
        return actor

    def tenant_context(self) -> TenantContext:
        """The database context for this principal's work (ADR-0011)."""
        return TenantContext(
            tenant_id=self.tenant_id, user_id=self.user_id, actor_type=self.actor_type
        )
