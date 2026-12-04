"""Exhaustive tests of the pure authorization policy against an independent oracle.

The oracle below restates the approved invariants directly (plan §18.4a + step 6 brief); it does
not reuse the implementation's code paths.
"""

from __future__ import annotations

import itertools
import uuid

import pytest

from nexus.core.security.api_keys import (
    InvalidApiKeyError,
    digests_match,
    generate_api_key,
    parse_api_key,
)
from nexus.core.security.authorization import (
    AuthorizationDenied,
    DenialReason,
    MemberRef,
    RoleRef,
    authorize,
    check_api_key_role,
    check_assignable_role,
    check_member_removal,
    check_role_change,
)
from nexus.core.security.permissions import (
    ALL_PERMISSIONS,
    API_KEY_FORBIDDEN_PERMISSIONS,
    SYSTEM_ROLE_RANKS,
)
from nexus.core.security.principal import Principal

# The approved matrix (plan §18.4a), restated independently.
_READ = {"tenant:read", "members:read", "roles:read"}
MATRIX: dict[str, set[str]] = {
    "owner": set(ALL_PERMISSIONS),
    "admin": set(ALL_PERMISSIONS) - {"tenant:transfer_ownership"},
    "developer": _READ
    | {
        "apikeys:manage",
        "documents:read",
        "documents:write",
        "chat:use",
        "agents:read",
        "agents:run",
        "agents:manage",
        "tools:manage",
        "gateway:use",
        "gateway:configure",
        "evals:read",
        "evals:write",
        "observability:read",
    },
    "member": _READ
    | {
        "documents:read",
        "documents:write",
        "chat:use",
        "agents:read",
        "agents:run",
        "gateway:use",
        "evals:read",
    },
    "approver": _READ | {"documents:read", "chat:use", "agents:read", "approvals:decide"},
    "viewer": _READ | {"documents:read", "chat:use", "agents:read"},
}
ROLES = list(SYSTEM_ROLE_RANKS)


def user(role: str, user_id: uuid.UUID | None = None) -> Principal:
    return Principal.for_user_session(
        tenant_id=uuid.uuid4(),
        user_id=user_id or uuid.uuid4(),
        membership_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        role=role,
        role_rank=SYSTEM_ROLE_RANKS[role],
        role_permissions=MATRIX[role],
    )


def key(role: str) -> Principal:
    return Principal.for_api_key(
        tenant_id=uuid.uuid4(),
        api_key_id=uuid.uuid4(),
        role=role,
        role_rank=SYSTEM_ROLE_RANKS[role],
        role_permissions=MATRIX[role],
    )


def ref(role: str) -> RoleRef:
    return RoleRef(role, SYSTEM_ROLE_RANKS[role])


def denied(fn: object, *args: object, **kwargs: object) -> DenialReason | None:
    try:
        fn(*args, **kwargs)  # type: ignore[operator]
    except AuthorizationDenied as exc:
        return exc.reason
    return None


# ================================================================== permission gate


@pytest.mark.parametrize(
    ("role", "permission"), list(itertools.product(ROLES, sorted(ALL_PERMISSIONS)))
)
def test_every_role_and_permission(role: str, permission: str) -> None:
    expected = None if permission in MATRIX[role] else DenialReason.MISSING_PERMISSION
    assert denied(authorize, user(role), permission) is expected


@pytest.mark.parametrize(
    ("role", "permission"),
    list(itertools.product(["developer", "member", "viewer"], sorted(ALL_PERMISSIONS))),
)
def test_api_key_permissions(role: str, permission: str) -> None:
    principal = key(role)
    # API keys are denied on routes that don't opt in, regardless of permission.
    assert denied(authorize, principal, permission) is DenialReason.API_KEY_NOT_ALLOWED
    allowed = permission in MATRIX[role] and permission not in API_KEY_FORBIDDEN_PERMISSIONS
    expected = None if allowed else DenialReason.MISSING_PERMISSION
    assert denied(authorize, principal, permission, allow_api_key=True) is expected


# ================================================================== role changes


def role_change_oracle(actor: str, target: str, new: str, owners: int, is_self: bool) -> str | None:
    if "members:manage" not in MATRIX[actor]:
        return "missing_permission"
    if is_self:
        return "self_role_change"
    rank = SYSTEM_ROLE_RANKS
    if rank[target] > rank[actor] or rank[new] > rank[actor]:
        return "insufficient_authority"
    if target == "owner" and new != "owner" and owners <= 1:
        return "last_owner"
    return None


@pytest.mark.parametrize(
    ("actor", "target", "new", "owners", "is_self"),
    [
        (a, t, n, o, s)
        for a, t, n, o, s in itertools.product(ROLES, ROLES, ROLES, [1, 2], [False, True])
        if not (s and t != a)
    ],  # self-targeting means the target IS the actor's own role
)
def test_role_change_matrix(actor: str, target: str, new: str, owners: int, is_self: bool) -> None:
    principal = user(actor)
    target_ref = MemberRef(
        user_id=principal.user_id if is_self else uuid.uuid4(), role=ref(target), active=True
    )
    result = denied(
        check_role_change,
        principal,
        target=target_ref,
        new_role=ref(new),
        active_owner_count=owners,
    )
    expected = role_change_oracle(actor, target, new, owners, is_self)
    assert (result.value if result else None) == expected


def test_admin_cannot_touch_owners_specifically() -> None:
    admin = user("admin")
    owner_member = MemberRef(uuid.uuid4(), ref("owner"), True)
    member = MemberRef(uuid.uuid4(), ref("member"), True)
    for case in (
        lambda: check_role_change(
            admin, target=member, new_role=ref("owner"), active_owner_count=1
        ),
        lambda: check_role_change(
            admin, target=owner_member, new_role=ref("admin"), active_owner_count=3
        ),
        lambda: check_member_removal(admin, target=owner_member, active_owner_count=3),
    ):
        assert denied(case) is DenialReason.INSUFFICIENT_AUTHORITY


def test_api_keys_never_manage_members() -> None:
    principal = key("developer")
    target = MemberRef(uuid.uuid4(), ref("viewer"), True)
    assert (
        denied(
            check_role_change,
            principal,
            target=target,
            new_role=ref("viewer"),
            active_owner_count=1,
        )
        is DenialReason.API_KEY_NOT_ALLOWED
    )
    assert (
        denied(check_member_removal, principal, target=target, active_owner_count=1)
        is DenialReason.API_KEY_NOT_ALLOWED
    )


# ================================================================== removal


@pytest.mark.parametrize(
    ("actor", "target", "owners", "is_self"),
    [
        (a, t, o, s)
        for a, t, o, s in itertools.product(ROLES, ROLES, [1, 2], [False, True])
        if not (s and t != a)
    ],
)
def test_member_removal_matrix(actor: str, target: str, owners: int, is_self: bool) -> None:
    principal = user(actor)
    target_ref = MemberRef(
        user_id=principal.user_id if is_self else uuid.uuid4(), role=ref(target), active=True
    )
    result = denied(check_member_removal, principal, target=target_ref, active_owner_count=owners)
    if is_self:  # self-leave: always allowed, except for the last owner
        expected = "last_owner" if target == "owner" and owners <= 1 else None
    elif "members:manage" not in MATRIX[actor]:
        expected = "missing_permission"
    elif SYSTEM_ROLE_RANKS[target] > SYSTEM_ROLE_RANKS[actor]:
        expected = "insufficient_authority"
    elif target == "owner" and owners <= 1:
        expected = "last_owner"
    else:
        expected = None
    assert (result.value if result else None) == expected


# ================================================================== invitation / API-key roles


@pytest.mark.parametrize(("actor", "role"), list(itertools.product(ROLES, ROLES)))
def test_assignable_roles_for_invitations(actor: str, role: str) -> None:
    result = denied(check_assignable_role, user(actor), ref(role))
    if "members:manage" not in MATRIX[actor]:
        assert result is DenialReason.MISSING_PERMISSION
    elif SYSTEM_ROLE_RANKS[role] > SYSTEM_ROLE_RANKS[actor]:
        assert result is DenialReason.INSUFFICIENT_AUTHORITY
    else:
        assert result is None


@pytest.mark.parametrize(("actor", "role"), list(itertools.product(ROLES, ROLES)))
def test_api_key_roles(actor: str, role: str) -> None:
    result = denied(check_api_key_role, user(actor), ref(role))
    if "apikeys:manage" not in MATRIX[actor]:
        assert result is DenialReason.MISSING_PERMISSION
    elif role not in {"developer", "member", "viewer"}:
        assert result is DenialReason.ROLE_NOT_ALLOWED_FOR_API_KEY  # never owner/admin/approver
    elif SYSTEM_ROLE_RANKS[role] > SYSTEM_ROLE_RANKS[actor]:
        assert result is DenialReason.INSUFFICIENT_AUTHORITY
    else:
        assert result is None
    # An API key can never mint keys, whatever its role.
    if role in {"developer", "member", "viewer"}:
        assert denied(check_api_key_role, key(role), ref("viewer")) is (
            DenialReason.API_KEY_NOT_ALLOWED
        )


# ================================================================== API-key format


def test_api_key_generation_and_parsing() -> None:
    generated = generate_api_key()
    assert generated.full_key.startswith(f"nx_live_{generated.prefix}_")
    assert len(generated.prefix) == 12
    parsed = parse_api_key(generated.full_key)
    assert parsed.prefix == generated.prefix
    assert digests_match(generated.digest, parsed.digest)
    assert generated.full_key not in repr(generated)
    assert generate_api_key().full_key != generated.full_key


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "nx_live_",
        "nx_live_short_secret",
        "nx_test_abcdefghijkl_" + "a" * 43,
        "nx_live_abcdefghijkl_" + "a" * 42,
        "nx_live_abc!efghijkl_" + "a" * 43,
        None,
    ],
)
def test_malformed_api_keys_rejected(bad: object) -> None:
    with pytest.raises(InvalidApiKeyError):
        parse_api_key(bad)  # type: ignore[arg-type]


def test_tampered_secret_does_not_match() -> None:
    generated = generate_api_key()
    tampered = generated.full_key[:-1] + ("A" if generated.full_key[-1] != "A" else "B")
    assert not digests_match(generated.digest, parse_api_key(tampered).digest)
