"""Authorization policy: pure, framework-free decisions over server-resolved state.

Every function takes a :class:`Principal` (built from database state on each request) plus
database-loaded facts about the target, and raises :class:`AuthorizationDenied` with a stable
reason code. Nothing here trusts client input or token claims for authority.

Invariants (plan §18.4a, M1 step 6), also backstopped by database triggers (migration 0006):

* one role per membership (schema);
* nobody changes their own role;
* only user sessions manage members; API keys never do;
* actors can only assign, change or remove roles at or below their own rank. An admin (80)
  can therefore never assign, demote, promote or remove an owner (100);
* the last active owner can be neither demoted nor removed (self-leave included);
* API keys may only carry developer/member/viewer roles at or below the creator's rank.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nexus.core.security.permissions import API_KEY_ALLOWED_ROLES
from nexus.core.security.principal import Principal

OWNER_ROLE = "owner"


class DenialReason(StrEnum):
    MISSING_PERMISSION = "missing_permission"
    API_KEY_NOT_ALLOWED = "api_key_not_allowed"
    SELF_ROLE_CHANGE = "self_role_change"
    INSUFFICIENT_AUTHORITY = "insufficient_authority"
    LAST_OWNER = "last_owner"
    ROLE_NOT_ALLOWED_FOR_API_KEY = "role_not_allowed_for_api_key"


class AuthorizationDenied(Exception):  # noqa: N818 - domain vocabulary
    def __init__(self, reason: DenialReason, permission: str | None = None) -> None:
        super().__init__(f"authorization denied: {reason.value}")
        self.reason = reason
        self.permission = permission


@dataclass(frozen=True, slots=True)
class RoleRef:
    name: str
    rank: int


@dataclass(frozen=True, slots=True)
class MemberRef:
    """A target membership, loaded from the database under the principal's tenant context."""

    user_id: object
    role: RoleRef
    active: bool


# ---------------------------------------------------------------------------- generic checks


def authorize(principal: Principal, permission: str, *, allow_api_key: bool = False) -> None:
    """The single permission gate used by every protected operation."""
    if principal.is_api_key and not allow_api_key:
        raise AuthorizationDenied(DenialReason.API_KEY_NOT_ALLOWED, permission)
    if not principal.has(permission):
        raise AuthorizationDenied(DenialReason.MISSING_PERMISSION, permission)


def _require_user_manager(principal: Principal) -> None:
    authorize(principal, "members:manage", allow_api_key=False)


def _check_authority(principal: Principal, *ranks: int) -> None:
    if any(rank > principal.role_rank for rank in ranks):
        raise AuthorizationDenied(DenialReason.INSUFFICIENT_AUTHORITY)


# ---------------------------------------------------------------------------- memberships


def check_role_change(
    principal: Principal, *, target: MemberRef, new_role: RoleRef, active_owner_count: int
) -> None:
    _require_user_manager(principal)
    if target.user_id == principal.user_id:
        raise AuthorizationDenied(DenialReason.SELF_ROLE_CHANGE)
    # Both the current and the requested role must be within the actor's authority.
    _check_authority(principal, target.role.rank, new_role.rank)
    if (
        target.active
        and target.role.name == OWNER_ROLE
        and new_role.name != OWNER_ROLE
        and active_owner_count <= 1
    ):
        raise AuthorizationDenied(DenialReason.LAST_OWNER)


def check_member_removal(
    principal: Principal, *, target: MemberRef, active_owner_count: int
) -> None:
    is_self = target.user_id == principal.user_id
    if is_self:
        if principal.is_api_key:  # unreachable for API keys (no user), kept explicit
            raise AuthorizationDenied(DenialReason.API_KEY_NOT_ALLOWED)
    else:
        _require_user_manager(principal)
        _check_authority(principal, target.role.rank)
    if target.active and target.role.name == OWNER_ROLE and active_owner_count <= 1:
        raise AuthorizationDenied(DenialReason.LAST_OWNER)


def check_assignable_role(principal: Principal, role: RoleRef) -> None:
    """For invitations: the invited role must be within the inviter's authority."""
    _require_user_manager(principal)
    _check_authority(principal, role.rank)


def check_api_key_role(principal: Principal, role: RoleRef) -> None:
    authorize(principal, "apikeys:manage", allow_api_key=False)
    if role.name not in API_KEY_ALLOWED_ROLES:
        raise AuthorizationDenied(DenialReason.ROLE_NOT_ALLOWED_FOR_API_KEY)
    _check_authority(principal, role.rank)
