"""Step 6: RBAC end-to-end against real PostgreSQL (RLS, restricted role) and the running app.

* Matrix: every system role x every permission, through real principal resolution (DB state).
* API keys: real keys inserted into the database, resolved per request.
* Invariants: service layer AND database backstop (migration 0006) with the service bypassed.
"""

from __future__ import annotations

import asyncio
import functools
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nexus.core.orm import new_uuid7
from nexus.core.security.api_keys import generate_api_key
from nexus.core.security.permissions import ALL_PERMISSIONS, API_KEY_FORBIDDEN_PERMISSIONS
from nexus.core.security.principal import Principal
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext, TenantDatabase
from nexus.main import create_app
from nexus.modules.audit.service import RequestMeta
from nexus.modules.identity.deps import PrincipalDep, UserPrincipalDep, require
from nexus.modules.identity.errors import ConflictError, ForbiddenError, NotFoundError
from tests.integration.auth_support import (
    Infra,
    audit_actions,
    bearer,
    login,
    signup,
    unique_email,
)
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.helpers import (
    ADMIN,
    APPROVER,
    DEVELOPER,
    MEMBER,
    OWNER,
    VIEWER,
)
from tests.unit.test_authorization import MATRIX

ROLE_IDS = {
    "owner": OWNER,
    "admin": ADMIN,
    "developer": DEVELOPER,
    "member": MEMBER,
    "approver": APPROVER,
    "viewer": VIEWER,
}


def _probe_path(permission: str, *, api_key: bool) -> str:
    return f"/v1/_probe/{'key' if api_key else 'user'}/{permission.replace(':', '/')}"


def build_app(infra: Infra) -> FastAPI:
    app = create_app(infra.settings())

    async def ok() -> dict[str, bool]:
        return {"ok": True}

    for permission in sorted(ALL_PERMISSIONS):
        app.add_api_route(
            _probe_path(permission, api_key=False), ok, dependencies=[Depends(require(permission))]
        )
        app.add_api_route(
            _probe_path(permission, api_key=True),
            ok,
            dependencies=[Depends(require(permission, allow_api_key=True))],
        )

    @app.get("/v1/_probe/user-only")
    async def user_only(principal: UserPrincipalDep) -> dict[str, str]:
        # Depends ONLY on the session-only dependency (no service-level re-checks).
        return {"role": principal.role}

    @app.get("/v1/_probe/membership/{membership_id}")
    async def membership(membership_id: uuid.UUID, principal: PrincipalDep) -> dict[str, str]:
        identity = app.state.identity
        async with identity.db.scoped(principal.tenant_context()) as s:
            row = (
                await s.execute(
                    text("SELECT id FROM memberships WHERE id = :id"), {"id": membership_id}
                )
            ).first()
        if row is None:
            raise NotFoundError()  # RLS hid it: cross-tenant ids are indistinguishable from absent
        return {"id": str(row[0])}

    return app


@dataclass
class Member:
    user_id: uuid.UUID
    membership_id: uuid.UUID
    token: str
    role: str


@dataclass
class World:
    client: TestClient
    tenant_id: uuid.UUID
    slug: str
    members: dict[str, Member]

    def principal(self, role: str) -> Principal:
        identity = self.client.app.state.identity  # type: ignore[attr-defined]
        result: Principal = self.client.portal.call(  # type: ignore[union-attr]
            identity.resolve_principal, self.members[role].token
        )
        return result

    def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return self.client.portal.call(functools.partial(fn, *args, **kwargs))  # type: ignore[union-attr]


async def _owner_sql(owner_conn: asyncpg.Connection, sql: str, *args: Any, tenant: Any) -> Any:
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant))
        return await owner_conn.fetchval(sql, *args)


async def _join(
    infra: Infra,
    owner_conn: asyncpg.Connection,
    client: TestClient,
    tenant: uuid.UUID,
    slug: str,
    role: str,
) -> Member:
    email = unique_email(role)
    with TestClient(build_app(infra), client=("203.0.113.20", 1)) as other:
        body = signup(other, email=email)
    user_id = uuid.UUID(body["user"]["id"])
    membership_id = await _owner_sql(
        owner_conn,
        "INSERT INTO memberships (id, tenant_id, user_id, role_id) "
        "VALUES (gen_random_uuid(), $1, $2, $3) RETURNING id",
        tenant,
        user_id,
        ROLE_IDS[role],
        tenant=tenant,
    )
    resp = login(client, email, tenant_slug=slug)
    assert resp.status_code == 200, resp.text
    return Member(user_id, membership_id, resp.json()["access_token"], role)


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
async def world(infra: Infra, owner_conn: asyncpg.Connection) -> Any:
    with TestClient(
        build_app(infra), client=("203.0.113.21", 1), raise_server_exceptions=False
    ) as client:
        owner_body = signup(client)
        tenant = uuid.UUID(owner_body["tenant"]["id"])
        slug = owner_body["tenant"]["slug"]
        owner_membership = await _owner_sql(
            owner_conn, "SELECT id FROM memberships WHERE tenant_id = $1", tenant, tenant=tenant
        )
        members = {
            "owner": Member(
                uuid.UUID(owner_body["user"]["id"]),
                owner_membership,
                owner_body["access_token"],
                "owner",
            )
        }
        for role in ("admin", "developer", "member", "approver", "viewer"):
            members[role] = await _join(infra, owner_conn, client, tenant, slug, role)
        yield World(client, tenant, slug, members)


async def _insert_key(db: TenantDatabase, world: World, role: str) -> str:
    generated = generate_api_key()
    owner = world.members["owner"]
    async with db.scoped(TenantContext(tenant_id=world.tenant_id, user_id=owner.user_id)) as s:
        await s.execute(
            text(
                "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, "
                "created_by) VALUES (gen_random_uuid(), :t, :n, :p, :h, :r, :by)"
            ),
            {
                "t": world.tenant_id,
                "n": f"{role} key",
                "p": generated.prefix,
                "h": generated.digest,
                "r": ROLE_IDS[role],
                "by": owner.user_id,
            },
        )
    return generated.full_key


# ================================================================== full matrix (HTTP)


def test_complete_role_permission_matrix_via_database(world: World) -> None:
    for role, member in world.members.items():
        granted = {
            permission
            for permission in ALL_PERMISSIONS
            if world.client.get(
                _probe_path(permission, api_key=False), headers=bearer(member.token)
            ).status_code
            == 200
        }
        assert granted == MATRIX[role], role
        # Denials are 403 (authenticated but not permitted), never 401/404.
        for permission in ALL_PERMISSIONS - granted:
            resp = world.client.get(
                _probe_path(permission, api_key=False), headers=bearer(member.token)
            )
            assert resp.status_code == 403


async def test_api_key_matrix_and_restrictions(world: World, app_db: TenantDatabase) -> None:
    for role in ("developer", "member", "viewer"):
        api_key = await _insert_key(app_db, world, role)
        headers = {"X-API-Key": api_key}
        granted = {
            p
            for p in ALL_PERMISSIONS
            if world.client.get(_probe_path(p, api_key=True), headers=headers).status_code == 200
        }
        assert granted == MATRIX[role] - API_KEY_FORBIDDEN_PERMISSIONS, role
        assert not granted & API_KEY_FORBIDDEN_PERMISSIONS
        # Routes that don't opt in to API keys deny them even for permissions they hold.
        assert (
            world.client.get(_probe_path("tenant:read", api_key=False), headers=headers).status_code
            == 403
        )
        # User-session-only endpoints: the dependency itself, and a real endpoint.
        assert world.client.get("/v1/_probe/user-only", headers=headers).status_code == 403
        assert world.client.get("/v1/me", headers=headers).status_code == 403
    owner = world.members["owner"]
    assert world.client.get("/v1/_probe/user-only", headers=bearer(owner.token)).status_code == 200


async def test_api_key_lifecycle_states(
    world: World, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    api_key = await _insert_key(app_db, world, "member")
    path = _probe_path("documents:read", api_key=True)
    assert world.client.get(path, headers={"X-API-Key": api_key}).status_code == 200
    tampered = api_key[:-1] + ("A" if api_key[-1] != "A" else "B")
    for bad in (tampered, "nx_live_short", "garbage", ""):
        assert world.client.get(path, headers={"X-API-Key": bad}).status_code == 401
    both = {"X-API-Key": api_key, **bearer(world.members["owner"].token)}
    assert world.client.get(path, headers=both).status_code == 400
    prefix = api_key.split("_")[2]
    await _owner_sql(
        owner_conn,
        "UPDATE api_keys SET revoked_at = now() WHERE prefix = $1",
        prefix,
        tenant=world.tenant_id,
    )
    assert world.client.get(path, headers={"X-API-Key": api_key}).status_code == 401
    expired = await _insert_key(app_db, world, "viewer")
    await _owner_sql(
        owner_conn,
        "UPDATE api_keys SET expires_at = created_at + interval '1 microsecond' WHERE prefix = $1",
        expired.split("_")[2],
        tenant=world.tenant_id,
    )
    assert world.client.get(path, headers={"X-API-Key": expired}).status_code == 401


async def test_api_key_role_limits_enforced_by_database(
    world: World, app_db: TenantDatabase
) -> None:
    owner, member = world.members["owner"], world.members["member"]
    for role in ("owner", "admin", "approver"):  # never assignable to keys (0003 trigger)
        with pytest.raises(DBAPIError, match="developer, member or viewer"):
            await _insert_key_as(app_db, world, owner.user_id, role)
    # A member lacks apikeys:manage: the 0006 backstop rejects even a viewer key.
    with pytest.raises(DBAPIError, match="apikeys:manage"):
        await _insert_key_as(app_db, world, member.user_id, "viewer")
    # A developer (60) can create keys only up to its own rank.
    await _insert_key_as(app_db, world, world.members["developer"].user_id, "developer")


async def _insert_key_as(db: TenantDatabase, world: World, actor: uuid.UUID, role: str) -> None:
    generated = generate_api_key()
    async with db.scoped(TenantContext(tenant_id=world.tenant_id, user_id=actor)) as s:
        await s.execute(
            text(
                "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, "
                "created_by) VALUES (gen_random_uuid(), :t, 'k', :p, :h, :r, :by)"
            ),
            {
                "t": world.tenant_id,
                "p": generated.prefix,
                "h": generated.digest,
                "r": ROLE_IDS[role],
                "by": actor,
            },
        )


async def test_suspended_tenant_and_revoked_membership(
    world: World, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    api_key = await _insert_key(app_db, world, "viewer")
    viewer = world.members["viewer"]
    path = _probe_path("tenant:read", api_key=False)
    await _owner_sql(
        owner_conn,
        "UPDATE memberships SET status = 'revoked' WHERE id = $1",
        viewer.membership_id,
        tenant=world.tenant_id,
    )
    assert world.client.get(path, headers=bearer(viewer.token)).status_code == 401
    await _owner_sql(
        owner_conn,
        "UPDATE tenants SET status = 'suspended' WHERE id = $1",
        world.tenant_id,
        tenant=world.tenant_id,
    )
    assert world.client.get(path, headers=bearer(world.members["owner"].token)).status_code == 403
    key_path = _probe_path("tenant:read", api_key=True)
    assert world.client.get(key_path, headers={"X-API-Key": api_key}).status_code == 403


def test_status_code_separation(world: World, infra: Infra) -> None:
    owner = world.members["owner"]
    path = _probe_path("tenant:read", api_key=False)
    assert world.client.get(path).status_code == 401
    for header in (
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer not.a.jwt"},
        {"Authorization": "token"},
    ):
        assert world.client.get(path, headers=header).status_code == 401
    assert (
        world.client.get(
            _probe_path("billing:read", api_key=False),
            headers=bearer(world.members["viewer"].token),
        ).status_code
        == 403
    )
    # Cross-tenant resource: hidden (404), never "forbidden" (403).
    with TestClient(build_app(infra), client=("203.0.113.22", 1)) as other:
        foreign_token = signup(other)["access_token"]
    resp = world.client.get(
        f"/v1/_probe/membership/{owner.membership_id}", headers=bearer(foreign_token)
    )
    assert resp.status_code == 404
    own = world.client.get(
        f"/v1/_probe/membership/{owner.membership_id}", headers=bearer(owner.token)
    )
    assert own.status_code == 200


async def test_denials_are_audited(world: World, owner_conn: asyncpg.Connection) -> None:
    world.client.get(
        _probe_path("billing:read", api_key=False), headers=bearer(world.members["viewer"].token)
    )
    rows = await audit_actions(owner_conn, world.tenant_id, action="authz.denied")
    assert any(
        "billing:read" in r["details"] and "missing_permission" in r["details"] for r in rows
    )


def test_unknown_permission_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="unknown permission"):
        require("billing:destroy")


# ================================================================== invariants via the service


def _change(world: World, actor: str, target: str, role: str) -> Any:
    identity = world.client.app.state.identity  # type: ignore[attr-defined]
    return world.call(
        identity.change_member_role,
        world.principal(actor),
        membership_id=world.members[target].membership_id,
        role=role,
        meta=RequestMeta(),
    )


def _remove(world: World, actor: str, target: str) -> Any:
    identity = world.client.app.state.identity  # type: ignore[attr-defined]
    return world.call(
        identity.remove_member,
        world.principal(actor),
        membership_id=world.members[target].membership_id,
        meta=RequestMeta(),
    )


async def test_owner_changes_role_with_audit_and_immediate_effect(
    world: World, owner_conn: asyncpg.Connection
) -> None:
    member = world.members["member"]
    _change(world, "owner", "member", "developer")
    # The member's sessions in this tenant were revoked: the old token is dead.
    assert (
        world.client.get(
            _probe_path("tenant:read", api_key=False), headers=bearer(member.token)
        ).status_code
        == 401
    )
    rows = await audit_actions(owner_conn, world.tenant_id, action="member.role_changed")
    details = [json.loads(r["details"]) for r in rows]
    assert {"from": "member", "to": "developer"}.items() <= details[-1].items()
    assert details[-1]["member_user_id"] == str(member.user_id)


@pytest.mark.parametrize(
    ("actor", "target", "role"),
    [
        ("admin", "member", "owner"),  # admin cannot promote to owner
        ("admin", "owner", "member"),  # admin cannot demote an owner
        ("member", "viewer", "member"),  # no members:manage
        ("developer", "viewer", "member"),
        ("viewer", "approver", "viewer"),
        ("owner", "owner", "admin"),
    ],  # no self role change
)
def test_forbidden_role_changes(world: World, actor: str, target: str, role: str) -> None:
    with pytest.raises(ForbiddenError):
        _change(world, actor, target, role)


def test_admin_can_manage_within_authority(world: World) -> None:
    _change(world, "admin", "viewer", "admin")  # up to its own rank
    _change(world, "admin", "member", "approver")


def test_admin_cannot_remove_owner_but_can_remove_members(world: World) -> None:
    with pytest.raises(ForbiddenError):
        _remove(world, "admin", "owner")
    _remove(world, "admin", "viewer")


def test_last_owner_cannot_leave_or_be_removed(world: World) -> None:
    with pytest.raises(ConflictError):
        _remove(world, "owner", "owner")  # self-leave of the only owner
    _change(world, "owner", "admin", "owner")  # second owner
    _remove(world, "owner", "owner")  # now the original owner may leave


def test_any_member_may_leave(world: World) -> None:
    _remove(world, "viewer", "viewer")


def test_cross_tenant_membership_is_not_found(world: World, infra: Infra) -> None:
    with TestClient(build_app(infra), client=("203.0.113.23", 1)) as other:
        foreign = signup(other)
    identity = world.client.app.state.identity  # type: ignore[attr-defined]
    foreign_principal = world.call(identity.resolve_principal, foreign["access_token"])
    with pytest.raises(NotFoundError):
        world.call(
            identity.change_member_role,
            foreign_principal,
            membership_id=world.members["member"].membership_id,
            role="viewer",
            meta=RequestMeta(),
        )


async def test_audit_failure_blocks_role_change(
    world: World, owner_conn: asyncpg.Connection
) -> None:
    identity = world.client.app.state.identity  # type: ignore[attr-defined]

    async def failing(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    original = identity.audit.record
    identity.audit.record = failing
    try:
        with pytest.raises(RuntimeError):
            _change(world, "owner", "member", "viewer")
    finally:
        identity.audit.record = original
    role = await _owner_sql(
        owner_conn,
        "SELECT r.name FROM memberships m JOIN roles r ON r.id = m.role_id WHERE m.id = $1",
        world.members["member"].membership_id,
        tenant=world.tenant_id,
    )
    assert role == "member"  # unchanged: no change without its audit record


# ================================================================== database backstop (no service)


async def _raw_update(
    db: TenantDatabase, world: World, actor: str, sql: str, **params: Any
) -> None:
    ctx = TenantContext(tenant_id=world.tenant_id, user_id=world.members[actor].user_id)
    async with db.scoped(ctx) as s:
        await s.execute(text(sql), params)


@pytest.mark.parametrize(
    ("actor", "target", "role", "message"),
    [
        ("owner", "owner", "admin", "own role"),
        ("admin", "owner", "admin", "insufficient authority"),
        ("admin", "member", "owner", "insufficient authority"),
        ("member", "viewer", "member", "members:manage"),
        ("developer", "viewer", "member", "members:manage"),
    ],
)
async def test_database_rejects_role_changes_even_without_service(
    world: World, app_db: TenantDatabase, actor: str, target: str, role: str, message: str
) -> None:
    with pytest.raises(DBAPIError, match=message):
        await _raw_update(
            app_db,
            world,
            actor,
            "UPDATE memberships SET role_id = :r WHERE id = :m",
            r=ROLE_IDS[role],
            m=world.members[target].membership_id,
        )


async def test_database_rejects_removing_last_owner_without_service(
    world: World, app_db: TenantDatabase
) -> None:
    with pytest.raises(DBAPIError, match="last owner"):
        await _raw_update(
            app_db,
            world,
            "owner",
            "UPDATE memberships SET status = 'revoked' WHERE id = :m",
            m=world.members["owner"].membership_id,
        )


async def test_concurrent_owner_removals_cannot_orphan_the_tenant(
    world: World, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    """Two owners remove each other at the same time: the advisory lock serializes the triggers,
    so exactly one succeeds and the tenant keeps an owner."""
    _change(world, "owner", "admin", "owner")  # owners: "owner" and "admin"
    first, second = world.members["owner"], world.members["admin"]
    started = asyncio.Event()

    async def remove(actor: Any, target: Any, hold: bool) -> str:
        ctx = TenantContext(tenant_id=world.tenant_id, user_id=actor.user_id)
        try:
            async with app_db.scoped(ctx) as s:
                await s.execute(
                    text("UPDATE memberships SET status = 'revoked' WHERE id = :m"),
                    {"m": target.membership_id},
                )
                if hold:
                    started.set()
                    await asyncio.sleep(0.5)  # keep the transaction (and lock) open
        except DBAPIError as exc:
            return "last_owner" if "last owner" in str(exc) else f"error: {exc}"
        return "ok"

    async def second_after_first() -> str:
        await started.wait()
        return await remove(second, first, hold=False)

    results = await asyncio.gather(remove(first, second, hold=True), second_after_first())
    assert sorted(results) == ["last_owner", "ok"], results
    owners = await _owner_sql(
        owner_conn,
        "SELECT count(*) FROM memberships WHERE tenant_id = $1 "
        "AND status = 'active' AND role_id = $2",
        world.tenant_id,
        OWNER,
        tenant=world.tenant_id,
    )
    assert owners == 1


# ================================================================== step 6 closeout (ADR-0015)
# Elevated (actorless) contexts: SYSTEM / TASK / OPERATOR, and API-key principals, whose database
# context also has no user. Migration 0007 makes all of them fail closed for membership and
# role-assignment changes through the runtime role.

ACTORLESS = [ActorType.SYSTEM, ActorType.TASK, ActorType.OPERATOR, ActorType.API_KEY]


def _elevated(world: World, actor: ActorType) -> TenantContext:
    if actor is ActorType.API_KEY:
        return TenantContext(tenant_id=world.tenant_id, actor_type=ActorType.API_KEY)
    purpose = {
        ActorType.SYSTEM: SystemPurpose.AUTH_REFRESH,
        ActorType.TASK: SystemPurpose.TASK_TENANT_DIAGNOSTIC,
        ActorType.OPERATOR: SystemPurpose.OPERATOR_SESSION_REVOCATION,
    }[actor]  # each actor type with a purpose it is allowed to hold (ADR-0018)
    return TenantContext(tenant_id=world.tenant_id, actor_type=actor, purpose=purpose)


async def _scoped_sql(db: TenantDatabase, ctx: TenantContext, sql: str, **params: Any) -> None:
    async with db.scoped(ctx) as s:
        await s.execute(text(sql), params)


async def _owner_fetch(owner_conn: asyncpg.Connection, world: World, sql: str, *args: Any) -> Any:
    async with owner_conn.transaction():
        await owner_conn.execute(
            "SELECT set_config('app.tenant_id', $1, true)", str(world.tenant_id)
        )
        return await owner_conn.fetch(sql, *args)


async def _membership_state(owner_conn: asyncpg.Connection, world: World, role: str) -> Any:
    rows = await _owner_fetch(
        owner_conn,
        world,
        "SELECT r.name AS role, m.status FROM memberships m JOIN roles r ON r.id = m.role_id "
        "WHERE m.id = $1",
        world.members[role].membership_id,
    )
    return dict(rows[0])


@pytest.mark.parametrize("actor", ACTORLESS)
async def test_actorless_runtime_context_cannot_change_memberships(
    world: World, app_db: TenantDatabase, owner_conn: asyncpg.Connection, actor: ActorType
) -> None:
    ctx = _elevated(world, actor)
    target = world.members["member"].membership_id
    for sql, params in (
        ("UPDATE memberships SET role_id = :r WHERE id = :m", {"r": OWNER, "m": target}),
        ("UPDATE memberships SET role_id = :r WHERE id = :m", {"r": VIEWER, "m": target}),
        ("UPDATE memberships SET status = 'revoked' WHERE id = :m", {"m": target}),
    ):
        with pytest.raises(DBAPIError, match="require an authenticated user actor") as info:
            await _scoped_sql(app_db, ctx, sql, **params)
        assert getattr(info.value.orig, "sqlstate", None) == "42501"
    assert await _membership_state(owner_conn, world, "member") == {
        "role": "member",
        "status": "active",
    }


@pytest.mark.parametrize("actor", ACTORLESS)
async def test_actorless_runtime_context_cannot_insert_or_reactivate_memberships(
    world: World,
    app_db: TenantDatabase,
    owner_conn: asyncpg.Connection,
    infra: Infra,
    actor: ActorType,
) -> None:
    with TestClient(build_app(infra), client=("203.0.113.30", 1)) as other:
        outsider = uuid.UUID(signup(other)["user"]["id"])
    ctx = _elevated(world, actor)
    with pytest.raises(DBAPIError, match="require an authenticated user actor"):
        await _scoped_sql(
            app_db,
            ctx,
            "INSERT INTO memberships (id, tenant_id, user_id, role_id) "
            "VALUES (gen_random_uuid(), :t, :u, :r)",
            t=world.tenant_id,
            u=outsider,
            r=OWNER,
        )
    # A removed member cannot be silently reinstated either.
    _remove(world, "owner", "viewer")
    with pytest.raises(DBAPIError, match="require an authenticated user actor"):
        await _scoped_sql(
            app_db,
            ctx,
            "UPDATE memberships SET status = 'active' WHERE id = :m",
            m=world.members["viewer"].membership_id,
        )
    assert (await _membership_state(owner_conn, world, "viewer"))["status"] == "revoked"


@pytest.mark.parametrize("actor", ACTORLESS)
async def test_actorless_runtime_context_cannot_assign_roles_to_invitations_or_keys(
    world: World, app_db: TenantDatabase, actor: ActorType
) -> None:
    ctx = _elevated(world, actor)
    generated = generate_api_key()
    with pytest.raises(DBAPIError, match=r"authenticated user actor with apikeys:manage"):
        await _scoped_sql(
            app_db,
            ctx,
            "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, created_by) "
            "VALUES (gen_random_uuid(), :t, 'k', :p, :h, :r, :by)",
            t=world.tenant_id,
            p=generated.prefix,
            h=generated.digest,
            r=VIEWER,
            by=world.members["owner"].user_id,
        )
    with pytest.raises(DBAPIError, match=r"authenticated user actor with members:manage"):
        await _scoped_sql(
            app_db,
            ctx,
            "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
            "expires_at) VALUES (gen_random_uuid(), :t, 'x@example.com', :r, :h, :by, "
            "now() + interval '1 day')",
            t=world.tenant_id,
            r=VIEWER,
            h=generated.digest,
            by=world.members["owner"].user_id,
        )


async def test_last_owner_rule_holds_for_the_trusted_migration_role(
    world: World, owner_conn: asyncpg.Connection
) -> None:
    """The migration role is exempt from actor checks (it can disable triggers anyway), but
    never from the last-owner rule."""
    with pytest.raises(asyncpg.CheckViolationError, match="last owner"):
        await _owner_sql(
            owner_conn,
            "UPDATE memberships SET status = 'revoked' WHERE id = $1",
            world.members["owner"].membership_id,
            tenant=world.tenant_id,
        )
    with pytest.raises(asyncpg.CheckViolationError, match="last owner"):
        await _owner_sql(
            owner_conn,
            "UPDATE memberships SET role_id = $1 WHERE id = $2",
            ADMIN,
            world.members["owner"].membership_id,
            tenant=world.tenant_id,
        )


async def test_elevated_context_keeps_audit_append_only(
    world: World, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    ctx = _elevated(world, ActorType.SYSTEM)
    await _scoped_sql(
        app_db,
        ctx,
        "INSERT INTO audit_log (id, tenant_id, actor_type, action, outcome) "
        "VALUES (:id, :t, 'system', 'closeout.probe', 'success')",
        id=new_uuid7(),
        t=world.tenant_id,
    )
    for sql in ("UPDATE audit_log SET action = 'x'", "DELETE FROM audit_log"):
        with pytest.raises(DBAPIError, match="permission denied"):
            await _scoped_sql(app_db, ctx, sql)
    assert await audit_actions(owner_conn, world.tenant_id, action="closeout.probe")


async def test_elevation_never_leaks_into_the_next_request(
    world: World, app_db: TenantDatabase
) -> None:
    """A pooled connection used by an elevated scope carries nothing into the next scope: a
    viewer's request afterwards is judged by the viewer's own authority."""
    await _scoped_sql(app_db, _elevated(world, ActorType.SYSTEM), "SELECT 1")
    with pytest.raises(DBAPIError, match="members:manage"):
        await _raw_update(
            app_db,
            world,
            "viewer",
            "UPDATE memberships SET role_id = :r WHERE id = :m",
            r=VIEWER,
            m=world.members["member"].membership_id,
        )


def test_api_key_principal_cannot_manage_members_through_the_service(world: World) -> None:
    identity = world.client.app.state.identity  # type: ignore[attr-defined]
    key_principal = Principal.for_api_key(
        tenant_id=world.tenant_id,
        api_key_id=uuid.uuid4(),
        role="developer",
        role_rank=60,
        role_permissions=frozenset(MATRIX["admin"]),  # even with forged permissions
    )
    membership = world.members["viewer"].membership_id
    with pytest.raises(ForbiddenError):
        world.call(
            identity.change_member_role,
            key_principal,
            membership_id=membership,
            role="admin",
            meta=RequestMeta(),
        )
    with pytest.raises(ForbiddenError):
        world.call(
            identity.remove_member, key_principal, membership_id=membership, meta=RequestMeta()
        )


# ------------------------------------------------------------------ creator-removed API keys


@dataclass
class Key:
    id: uuid.UUID
    full: str


async def _create_key(app_db: TenantDatabase, world: World, creator: str, role: str) -> Key:
    generated = generate_api_key()
    actor = world.members[creator].user_id
    async with app_db.scoped(TenantContext(tenant_id=world.tenant_id, user_id=actor)) as s:
        key_id = (
            await s.execute(
                text(
                    "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, "
                    "created_by) VALUES (gen_random_uuid(), :t, :n, :p, :h, :r, :by) RETURNING id"
                ),
                {
                    "t": world.tenant_id,
                    "n": f"{creator} {role}",
                    "p": generated.prefix,
                    "h": generated.digest,
                    "r": ROLE_IDS[role],
                    "by": actor,
                },
            )
        ).scalar_one()
    return Key(key_id, generated.full_key)


def _key_status(world: World, key: Key) -> int:
    path = _probe_path("documents:read", api_key=True)
    status: int = world.client.get(path, headers={"X-API-Key": key.full}).status_code
    return status


async def _revoked_at(owner_conn: asyncpg.Connection, world: World) -> dict[uuid.UUID, Any]:
    rows = await _owner_fetch(owner_conn, world, "SELECT id, revoked_at FROM api_keys")
    return {r["id"]: r["revoked_at"] for r in rows}


async def _audit_rows(owner_conn: asyncpg.Connection, world: World, action: str) -> list[Any]:
    rows = await _owner_fetch(
        owner_conn,
        world,
        "SELECT tenant_id, actor_id, resource_type, resource_id, details::text AS details "
        "FROM audit_log WHERE action = $1 ORDER BY created_at",
        action,
    )
    return [{**dict(r), "details": json.loads(r["details"])} for r in rows]


@pytest.fixture
async def keyed(world: World, app_db: TenantDatabase) -> dict[str, list[Key]]:
    """Keys by creator: the developer has two, the admin and the owner one each."""
    return {
        "developer": [
            await _create_key(app_db, world, "developer", "developer"),
            await _create_key(app_db, world, "developer", "viewer"),
        ],
        "admin": [await _create_key(app_db, world, "admin", "member")],
        "owner": [await _create_key(app_db, world, "owner", "viewer")],
    }


async def test_removal_revokes_only_that_members_keys(
    world: World, keyed: dict[str, list[Key]], owner_conn: asyncpg.Connection
) -> None:
    for keys in keyed.values():
        assert all(_key_status(world, k) == 200 for k in keys)

    _remove(world, "owner", "developer")

    revoked = await _revoked_at(owner_conn, world)
    for k in keyed["developer"]:
        assert revoked[k.id] is not None
        assert _key_status(world, k) == 401  # fails authentication immediately
    for k in keyed["admin"] + keyed["owner"]:
        assert revoked[k.id] is None
        assert _key_status(world, k) == 200  # other members' keys stay valid

    developer = world.members["developer"]
    removed = (await _audit_rows(owner_conn, world, "member.removed"))[-1]
    assert removed["details"]["revoked_key_count"] == 2
    assert removed["details"]["member_user_id"] == str(developer.user_id)
    key_rows = await _audit_rows(owner_conn, world, "api_key.revoked")
    assert sorted(r["resource_id"] for r in key_rows) == sorted(
        str(k.id) for k in keyed["developer"]
    )
    for row in key_rows:  # tenant ownership and creator attribution preserved
        assert row["tenant_id"] == world.tenant_id
        assert row["resource_type"] == "api_key"
        assert row["actor_id"] == world.members["owner"].user_id
        assert row["details"] == {
            "reason": "creator_membership_removed",
            "created_by": str(developer.user_id),
            "membership_id": str(developer.membership_id),
        }
    # The revoked keys keep their tenant and creator: no transfer, no deletion.
    kept = await _owner_fetch(
        owner_conn,
        world,
        "SELECT tenant_id, created_by FROM api_keys WHERE id = ANY($1::uuid[])",
        [k.id for k in keyed["developer"]],
    )
    assert {(r["tenant_id"], r["created_by"]) for r in kept} == {
        (world.tenant_id, developer.user_id)
    }


async def test_already_revoked_keys_are_untouched_and_not_recounted(
    world: World, keyed: dict[str, list[Key]], owner_conn: asyncpg.Connection
) -> None:
    first = keyed["developer"][0]
    await _owner_sql(
        owner_conn,
        "UPDATE api_keys SET revoked_at = now() - interval '1 day' WHERE id = $1",
        first.id,
        tenant=world.tenant_id,
    )
    before = (await _revoked_at(owner_conn, world))[first.id]
    _remove(world, "owner", "developer")
    assert (await _revoked_at(owner_conn, world))[first.id] == before
    removed = (await _audit_rows(owner_conn, world, "member.removed"))[-1]
    assert removed["details"]["revoked_key_count"] == 1
    key_rows = await _audit_rows(owner_conn, world, "api_key.revoked")
    assert [r["resource_id"] for r in key_rows] == [str(keyed["developer"][1].id)]


async def test_self_leave_revokes_own_keys(world: World, keyed: dict[str, list[Key]]) -> None:
    _remove(world, "admin", "admin")
    assert _key_status(world, keyed["admin"][0]) == 401
    assert all(_key_status(world, k) == 200 for k in keyed["developer"] + keyed["owner"])


async def test_role_change_does_not_revoke_keys(world: World, keyed: dict[str, list[Key]]) -> None:
    _change(world, "owner", "developer", "member")
    assert all(_key_status(world, k) == 200 for k in keyed["developer"])


async def test_failed_last_owner_removal_revokes_nothing(
    world: World, keyed: dict[str, list[Key]], owner_conn: asyncpg.Connection
) -> None:
    with pytest.raises(ConflictError):
        _remove(world, "owner", "owner")
    assert _key_status(world, keyed["owner"][0]) == 200
    assert all(v is None for v in (await _revoked_at(owner_conn, world)).values())


@pytest.mark.parametrize("failing_action", ["member.removed", "api_key.revoked"])
async def test_audit_failure_rolls_back_removal_and_revocation(
    world: World,
    keyed: dict[str, list[Key]],
    owner_conn: asyncpg.Connection,
    failing_action: str,
) -> None:
    """Whichever audit row fails (the membership row or a per-key row), nothing survives:
    membership still active, keys still live and authenticating."""
    identity = world.client.app.state.identity  # type: ignore[attr-defined]
    original = identity.audit.record

    async def flaky(session: Any, *, event: Any, **kwargs: Any) -> None:
        if event.action == failing_action:
            raise RuntimeError("audit store down")
        await original(session, event=event, **kwargs)

    identity.audit.record = flaky
    try:
        with pytest.raises(RuntimeError, match="audit store down"):
            _remove(world, "owner", "developer")
    finally:
        identity.audit.record = original
    assert (await _membership_state(owner_conn, world, "developer"))["status"] == "active"
    assert all(v is None for v in (await _revoked_at(owner_conn, world)).values())
    assert all(_key_status(world, k) == 200 for k in keyed["developer"])
    assert await _audit_rows(owner_conn, world, "member.removed") == []
    assert await _audit_rows(owner_conn, world, "api_key.revoked") == []


async def test_revocation_failure_rolls_back_removal(
    world: World,
    keyed: dict[str, list[Key]],
    owner_conn: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus.modules.identity import repository

    async def broken(*args: Any, **kwargs: Any) -> list[uuid.UUID]:
        raise RuntimeError("revocation failed")

    monkeypatch.setattr(repository, "revoke_api_keys_created_by", broken)
    with pytest.raises(RuntimeError, match="revocation failed"):
        _remove(world, "owner", "developer")
    assert (await _membership_state(owner_conn, world, "developer"))["status"] == "active"
    assert all(_key_status(world, k) == 200 for k in keyed["developer"])


async def test_database_backstop_revokes_keys_on_any_removal_path(
    world: World, keyed: dict[str, list[Key]], app_db: TenantDatabase
) -> None:
    """Service bypassed: a raw, authorized membership revocation still kills the member's keys
    (migration 0007 trigger), and only theirs."""
    await _raw_update(
        app_db,
        world,
        "owner",
        "UPDATE memberships SET status = 'revoked' WHERE id = :m",
        m=world.members["developer"].membership_id,
    )
    assert all(_key_status(world, k) == 401 for k in keyed["developer"])
    assert all(_key_status(world, k) == 200 for k in keyed["admin"] + keyed["owner"])


async def test_key_revocation_is_final(
    world: World,
    keyed: dict[str, list[Key]],
    app_db: TenantDatabase,
    owner_conn: asyncpg.Connection,
) -> None:
    _remove(world, "owner", "developer")
    key = keyed["developer"][0]
    for value in ("NULL", "now() + interval '1 day'"):
        with pytest.raises(DBAPIError, match="revocation is final"):
            await _raw_update(
                app_db,
                world,
                "owner",
                f"UPDATE api_keys SET revoked_at = {value} WHERE id = :k",
                k=key.id,
            )
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="revocation is final"):
        await _owner_sql(
            owner_conn,
            "UPDATE api_keys SET revoked_at = NULL WHERE id = $1",
            key.id,
            tenant=world.tenant_id,
        )
    assert _key_status(world, key) == 401
    # A live key can still be revoked normally.
    await _raw_update(
        app_db,
        world,
        "owner",
        "UPDATE api_keys SET revoked_at = now() WHERE id = :k",
        k=keyed["owner"][0].id,
    )
    assert _key_status(world, keyed["owner"][0]) == 401
