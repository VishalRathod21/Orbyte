"""Step 7: tenant, member, role and API-key management over HTTP.

Real PostgreSQL (restricted ``nexus_app`` role, RLS, migrations 0006-0009), Redis, and the app.
Organizations are built through the real invitation flow (``mgmt_support``).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from fastapi.testclient import TestClient

from nexus.core.security.permissions import ALL_PERMISSIONS, SYSTEM_ROLE_RANKS
from tests.integration.auth_support import Infra, audit_actions, unique_email
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.mgmt_support import ROLES, Org, key_headers, new_org, org_client, owner_sql
from tests.unit.test_authorization import MATRIX


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
def client(infra: Infra) -> Iterator[TestClient]:
    with org_client(infra, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client)


@pytest.fixture
def other(infra: Infra) -> Iterator[Org]:
    """A second, unrelated organization (its own app instance)."""
    with org_client(infra, ip="203.0.113.60") as c:
        yield new_org(c, with_roles=("owner", "member"))


def _later(days: int = 30) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


# ================================================================== tenant


def test_any_member_and_permitted_keys_read_the_tenant(org: Org) -> None:
    for role in ROLES:
        resp = org.get("/v1/tenant", role)
        assert resp.status_code == 200, role
        body = resp.json()
        assert body["id"] == str(org.tenant_id)
        assert body["slug"] == org.slug
        assert body["status"] == "active"
        assert body["settings"] == {}
    secret = org.api_key("viewer")["secret"]
    assert org.get("/v1/tenant", key_headers(secret)).json()["id"] == str(org.tenant_id)


async def test_tenant_update_permissions_validation_and_audit(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    new = {"name": "Renamed Org", "settings": {"theme": "dark", "limits": {"seats": 10}}}
    for role in ("developer", "member", "approver", "viewer"):
        assert org.patch("/v1/tenant", role, json=new).status_code == 403, role
    assert (
        org.patch("/v1/tenant", key_headers(org.api_key()["secret"]), json=new).status_code == 403
    )
    resp = org.patch("/v1/tenant", "admin", json=new)
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Renamed Org"
    assert resp.json()["settings"] == new["settings"]
    rows = await audit_actions(owner_conn, org.tenant_id, action="tenant.updated")
    details = json.loads(rows[-1]["details"])
    assert details["changed"] == ["name", "settings"]
    assert details["name"] == {"from": "Test Org", "to": "Renamed Org"}
    assert details["settings_keys"] == ["limits", "theme"]
    assert "dark" not in rows[-1]["details"]  # values never enter the audit trail
    # No-op update: no new audit row.
    assert org.patch("/v1/tenant", "owner", json=new).status_code == 200
    assert len(await audit_actions(owner_conn, org.tenant_id, action="tenant.updated")) == 1
    for bad in (
        {"name": ""},
        {"name": "x" * 201},
        {"slug": "new-slug"},  # immutable through the API
        {"status": "active"},
        {"plan": "enterprise"},
        {"settings": {"openai_api_key": "sk-123"}},  # never a credential store
        {"settings": {"nested": {"db_password": "x"}}},
        {"settings": {"blob": "x" * 9000}},
        {"settings": {"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}}},
        {"settings": ["not", "an", "object"]},
    ):
        assert org.patch("/v1/tenant", "owner", json=bad).status_code == 422, bad
    assert org.get("/v1/tenant", "owner").json()["name"] == "Renamed Org"


@pytest.mark.parametrize(("before", "after"), [(1, True), (True, 1), (0, False), (1.0, 1)])
async def test_settings_changes_are_compared_as_json_not_python_values(
    org: Org, owner_conn: asyncpg.Connection, before: object, after: object
) -> None:
    """G2.12 fix: Python's 1 == True hid a change, so an opt-in set to true was never saved."""
    key = "quality_models_enabled"
    assert org.patch("/v1/tenant", "owner", json={"settings": {key: before}}).status_code == 200
    resp = org.patch("/v1/tenant", "owner", json={"settings": {key: after}})
    assert resp.status_code == 200, resp.text
    stored = org.get("/v1/tenant", "owner").json()["settings"][key]
    assert (type(stored), stored) == (type(after), after)
    rows = await audit_actions(owner_conn, org.tenant_id, action="tenant.updated")
    assert json.loads(rows[-1]["details"])["settings_keys"] == [key]
    assert len(rows) == 2  # both updates audited


async def test_tenant_update_rolls_back_without_its_audit_record(org: Org) -> None:
    identity = org.client.app.state.identity  # type: ignore[attr-defined]
    original = identity.audit.record

    async def failing(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    identity.audit.record = failing
    try:
        assert org.patch("/v1/tenant", "owner", json={"name": "Never"}).status_code == 500
    finally:
        identity.audit.record = original
    assert org.get("/v1/tenant", "owner").json()["name"] == "Test Org"


# ================================================================== roles


def test_roles_listing_matches_the_catalog(org: Org) -> None:
    for who in ("viewer", key_headers(org.api_key("member")["secret"])):
        roles = org.get("/v1/roles", who).json()
        assert [r["name"] for r in roles] == list(SYSTEM_ROLE_RANKS)  # ordered by rank
        for role in roles:
            assert role["rank"] == SYSTEM_ROLE_RANKS[role["name"]]
            assert set(role["permissions"]) == MATRIX[role["name"]]
            assert set(role["permissions"]) <= ALL_PERMISSIONS


# ================================================================== members


def test_member_listing_paginates_and_filters(org: Org) -> None:
    everyone = {str(a.membership_id) for a in org.accounts.values()}
    for who in ("viewer", key_headers(org.api_key("viewer")["secret"])):
        seen: list[str] = []
        cursor = None
        while True:
            params: dict[str, Any] = {"limit": 2}
            if cursor:
                params["cursor"] = cursor
            page = org.get("/v1/members", who, params=params)
            assert page.status_code == 200, page.text
            data = page.json()
            assert len(data["items"]) <= 2
            seen += [m["membership_id"] for m in data["items"]]
            cursor = data["next_cursor"]
            if not cursor:
                break
        assert set(seen) == everyone
        assert len(seen) == len(everyone)
    item = org.get("/v1/members", "owner", params={"limit": 100}).json()["items"][0]
    assert set(item) == {"membership_id", "user", "role", "status", "created_at"}
    assert set(item["user"]) == {"id", "email", "full_name"}
    for bad in ({"limit": 0}, {"limit": 101}, {"status": "pending"}, {"cursor": "%%%"},
                {"cursor": "W10"}, {"cursor": "x" * 300}):  # fmt: skip
        assert org.get("/v1/members", "owner", params=bad).status_code == 422, bad


async def test_role_change_rules(org: Org, owner_conn: asyncpg.Connection) -> None:
    def change(who: str, target: str, role: str) -> Any:
        return org.patch(f"/v1/members/{org[target].membership_id}", who, json={"role": role})

    resp = change("owner", "member", "developer")
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "developer"
    assert resp.json()["membership_id"] == str(org["member"].membership_id)
    assert org.get("/v1/me", "member").status_code == 401  # sessions revoked immediately
    assert change("admin", "viewer", "owner").status_code == 403  # admin can't promote to owner
    assert change("admin", "owner", "viewer").status_code == 403  # nor demote an owner
    assert change("admin", "admin", "viewer").status_code == 403  # no self change
    assert change("developer", "viewer", "member").status_code == 403  # no members:manage
    assert change("owner", "viewer", "superuser").status_code == 422  # unknown role
    assert change("owner", "viewer", "BAD ROLE").status_code == 422
    assert change("admin", "viewer", "member").status_code == 200  # within authority
    same = change("owner", "approver", "approver")  # no-op: no revocation, no audit
    assert same.status_code == 200
    assert org.get("/v1/me", "approver").status_code == 200
    assert (
        org.patch(f"/v1/members/{uuid.uuid4()}", "owner", json={"role": "viewer"}).status_code
        == 404
    )
    denials = await audit_actions(owner_conn, org.tenant_id, action="authz.denied")
    assert {json.loads(r["details"])["reason"] for r in denials} >= {
        "insufficient_authority", "self_role_change", "missing_permission",
    }  # fmt: skip
    changed = await audit_actions(owner_conn, org.tenant_id, action="member.role_changed")
    assert len(changed) == 2


async def test_removal_rules_and_last_owner(org: Org, owner_conn: asyncpg.Connection) -> None:
    def remove(who: str, target: str) -> Any:
        return org.delete(f"/v1/members/{org[target].membership_id}", who)

    assert remove("admin", "owner").status_code == 403
    assert remove("member", "viewer").status_code == 403
    assert remove("admin", "approver").status_code == 204
    assert org.get("/v1/me", "approver").status_code == 401  # effective immediately
    assert remove("admin", "approver").status_code == 204  # idempotent
    removed = await audit_actions(owner_conn, org.tenant_id, action="member.removed")
    assert len(removed) == 1  # the repeat changed nothing and audited nothing
    assert remove("viewer", "viewer").status_code == 204  # self-leave needs no permission
    assert remove("owner", "owner").status_code == 409  # the last owner can't leave
    assert org.patch(f"/v1/members/{org['viewer'].membership_id}", "owner",
                     json={"role": "member"}).status_code == 409  # removed: not active  # fmt: skip
    everyone = org.get("/v1/members", "owner", params={"status": "all"}).json()["items"]
    statuses = {m["membership_id"]: m["status"] for m in everyone}
    assert statuses[str(org["approver"].membership_id)] == "revoked"
    revoked = org.get("/v1/members", "owner", params={"status": "revoked"}).json()["items"]
    assert {m["status"] for m in revoked} == {"revoked"}


async def test_removal_revokes_the_members_keys_atomically_with_audit(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    dev_key = org.api_key("viewer", who="developer")
    owner_key = org.api_key("viewer")
    assert org.delete(f"/v1/members/{org['developer'].membership_id}", "admin").status_code == 204
    assert org.get("/v1/tenant", key_headers(dev_key["secret"])).status_code == 401
    assert org.get("/v1/tenant", key_headers(owner_key["secret"])).status_code == 200  # untouched
    rows = await audit_actions(owner_conn, org.tenant_id, action="api_key.revoked")
    details = [json.loads(r["details"]) for r in rows]
    assert details[-1]["reason"] == "creator_membership_removed"
    assert details[-1]["created_by"] == str(org["developer"].user_id)
    keys = org.get("/v1/api-keys", "owner", params={"status": "revoked"}).json()["items"]
    assert dev_key["api_key"]["id"] in [k["id"] for k in keys]


# ================================================================== API keys


async def test_api_key_lifecycle(org: Org, owner_conn: asyncpg.Connection) -> None:
    payload = {"name": " ci deploy ", "role": "developer", "expires_at": _later()}
    created = org.post("/v1/api-keys", "developer", json=payload)
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"
    body = created.json()
    secret, key = body["secret"], body["api_key"]
    assert secret.startswith(f"nx_live_{key['prefix']}_")
    assert key["name"] == "ci deploy"
    assert key["role"] == "developer"
    assert key["status"] == "active"
    assert key["created_by"] == str(org["developer"].user_id)
    # The secret works, exactly once displayed: listings and audit never contain it.
    assert org.get("/v1/members", key_headers(secret)).status_code == 200
    listing = org.get("/v1/api-keys", "admin").json()
    assert key["id"] in [k["id"] for k in listing["items"]]
    assert secret not in json.dumps(listing)
    assert "secret" not in listing["items"][0]
    assert "key_hash" not in json.dumps(listing)
    audited = await audit_actions(owner_conn, org.tenant_id, action="api_key.created")
    assert secret not in str(audited)
    assert json.loads(audited[-1]["details"])["prefix"] == key["prefix"]
    last_used = org.get("/v1/api-keys", "owner").json()["items"]
    assert next(k for k in last_used if k["id"] == key["id"])["last_used_at"] is not None
    # Revocation: effective on the next request, idempotent, and final.
    path = f"/v1/api-keys/{key['id']}"
    assert org.delete(path, "member").status_code == 403
    assert org.delete(path, "developer").status_code == 204
    assert org.get("/v1/members", key_headers(secret)).status_code == 401
    assert org.delete(path, "owner").status_code == 204
    revoked = await audit_actions(owner_conn, org.tenant_id, action="api_key.revoked")
    assert len(revoked) == 1
    assert json.loads(revoked[0]["details"])["reason"] == "revoked_by_user"
    assert (
        org.get("/v1/api-keys", "owner", params={"status": "revoked"}).json()["items"][0]["id"]
        == key["id"]
    )
    assert org.delete(f"/v1/api-keys/{uuid.uuid4()}", "owner").status_code == 404


def test_api_key_creation_rules(org: Org) -> None:
    def create(who: str | dict[str, str], **body: Any) -> int:
        payload = {"name": "k", "role": "viewer", **body}
        return org.post("/v1/api-keys", who, json=payload).status_code

    for role in ("owner", "admin", "approver"):
        assert create("owner", role=role) == 422, role  # never allowed for keys
    for role in ("member", "approver", "viewer"):
        assert create(role) == 403, role  # no apikeys:manage
    assert create(key_headers(org.api_key()["secret"])) == 403  # keys never mint keys
    assert create("owner", role="nope") == 422
    assert create("owner", name="") == 422
    assert create("owner", name="x" * 101) == 422
    assert create("owner", name="   ") == 422
    assert create("owner", expires_at=(datetime.now(UTC) - timedelta(days=1)).isoformat()) == 422
    assert (
        create("owner", expires_at=(datetime.now(UTC) + timedelta(seconds=30)).isoformat()) == 422
    )
    assert create("owner", expires_at=_later(800)) == 422
    assert create("owner", expires_at="2030-01-01T00:00:00") == 422  # naive timestamp
    assert create("owner", extra="field") == 422
    assert create("developer", role="developer") == 201


def test_api_key_principals_get_only_their_permitted_permissions(org: Org) -> None:
    secret = org.api_key("developer")["secret"]
    headers = key_headers(secret)
    # Read endpoints that opt in to API keys:
    for path in ("/v1/tenant", "/v1/members", "/v1/roles"):
        assert org.get(path, headers).status_code == 200, path
    # Session-only endpoints, even though a developer *user* holds apikeys:manage:
    session_only = [
        ("patch", "/v1/tenant", {"json": {"name": "x"}}),
        ("patch", f"/v1/members/{org['viewer'].membership_id}", {"json": {"role": "member"}}),
        ("delete", f"/v1/members/{org['viewer'].membership_id}", {}),
        ("post", "/v1/invitations", {"json": {"email": unique_email(), "role": "viewer"}}),
        ("get", "/v1/invitations", {}),
        ("delete", f"/v1/invitations/{uuid.uuid4()}", {}),
        ("get", "/v1/api-keys", {}),
        ("post", "/v1/api-keys", {"json": {"name": "k", "role": "viewer"}}),
        ("delete", f"/v1/api-keys/{uuid.uuid4()}", {}),
        ("get", "/v1/audit-log", {}),
        ("get", "/v1/me", {}),
    ]
    for method, path, kwargs in session_only:
        resp = getattr(org, method)(path, headers, **kwargs)
        assert resp.status_code == 403, (method, path, resp.status_code)
    assert org.get("/v1/members", "viewer").json()["items"]  # the viewer is still there


async def test_api_key_creation_rolls_back_without_its_audit_record(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    identity = org.client.app.state.identity  # type: ignore[attr-defined]
    original = identity.audit.record

    async def failing(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    before = await owner_sql(owner_conn, "SELECT count(*) AS n FROM api_keys",
                             tenant=org.tenant_id)  # fmt: skip
    identity.audit.record = failing
    try:
        resp = org.post("/v1/api-keys", "owner", json={"name": "k", "role": "viewer"})
    finally:
        identity.audit.record = original
    assert resp.status_code == 500
    after = await owner_sql(owner_conn, "SELECT count(*) AS n FROM api_keys",
                            tenant=org.tenant_id)  # fmt: skip
    assert after[0]["n"] == before[0]["n"]


async def test_key_revocation_rolls_back_without_its_audit_record(org: Org) -> None:
    created = org.api_key("viewer")
    identity = org.client.app.state.identity  # type: ignore[attr-defined]
    original = identity.audit.record

    async def failing(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    identity.audit.record = failing
    try:
        resp = org.delete(f"/v1/api-keys/{created['api_key']['id']}", "owner")
    finally:
        identity.audit.record = original
    assert resp.status_code == 500
    assert org.get("/v1/tenant", key_headers(created["secret"])).status_code == 200  # still live


def test_api_key_listing_paginates(org: Org) -> None:
    ids = {org.api_key("viewer", name=f"k{i}")["api_key"]["id"] for i in range(5)}
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2, "status": "all"}
        if cursor:
            params["cursor"] = cursor
        data = org.get("/v1/api-keys", "owner", params=params).json()
        seen += [k["id"] for k in data["items"]]
        cursor = data["next_cursor"]
        if not cursor:
            break
    assert ids <= set(seen)
    assert len(seen) == len(set(seen))


# ================================================================== isolation & suspension


def test_other_tenants_resources_look_missing(org: Org, other: Org) -> None:
    foreign_member = other["member"].membership_id
    foreign_key = other.api_key("viewer")
    foreign_invite = other.invite("owner", unique_email(), "viewer").json()["invitation"]["id"]
    assert org.patch(f"/v1/members/{foreign_member}", "owner",
                     json={"role": "viewer"}).status_code == 404  # fmt: skip
    assert org.delete(f"/v1/members/{foreign_member}", "owner").status_code == 404
    assert org.delete(f"/v1/api-keys/{foreign_key['api_key']['id']}", "owner").status_code == 404
    assert org.delete(f"/v1/invitations/{foreign_invite}", "owner").status_code == 404
    # Lists only ever contain this tenant's rows.
    members = org.get("/v1/members", "owner", params={"status": "all", "limit": 100}).json()
    assert str(foreign_member) not in [m["membership_id"] for m in members["items"]]
    keys = org.get("/v1/api-keys", "owner", params={"status": "all", "limit": 100}).json()
    assert foreign_key["api_key"]["id"] not in [k["id"] for k in keys["items"]]
    # A foreign key authenticates only into its own tenant.
    assert org.get("/v1/tenant", key_headers(foreign_key["secret"])).json()["id"] == str(
        other.tenant_id
    )
    # And the foreign resources are untouched.
    assert other.get("/v1/tenant", key_headers(foreign_key["secret"])).status_code == 200
    assert other.get("/v1/me", "member").status_code == 200


async def test_suspension_takes_effect_immediately_for_sessions_and_keys(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    secret = org.api_key("viewer")["secret"]
    await owner_sql(owner_conn, "UPDATE tenants SET status = 'suspended' WHERE id = $1",
                    org.tenant_id, tenant=org.tenant_id)  # fmt: skip
    try:
        for path in ("/v1/tenant", "/v1/members", "/v1/roles", "/v1/api-keys", "/v1/audit-log",
                     "/v1/invitations"):  # fmt: skip
            assert org.get(path, "owner").status_code == 403, path
        assert org.get("/v1/tenant", key_headers(secret)).status_code == 403
        assert org.patch("/v1/tenant", "owner", json={"name": "x"}).status_code == 403
    finally:
        await owner_sql(owner_conn, "UPDATE tenants SET status = 'active' WHERE id = $1",
                        org.tenant_id, tenant=org.tenant_id)  # fmt: skip
    assert org.get("/v1/tenant", "owner").status_code == 200


def test_unauthenticated_requests_are_401(org: Org) -> None:
    for path in ("/v1/tenant", "/v1/members", "/v1/roles", "/v1/api-keys", "/v1/audit-log",
                 "/v1/invitations"):  # fmt: skip
        assert org.client.get(path).status_code == 401, path
        assert org.client.get(path, headers={"X-API-Key": "nx_live_bogus"}).status_code == 401
