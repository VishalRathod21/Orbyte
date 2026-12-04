"""Step 7: invitation lifecycle over HTTP (real PostgreSQL as nexus_app, Redis, migration 0009).

Covers creation, one-time tokens, acceptance (new and existing accounts), expiry, replay,
revocation, role boundaries, tenant isolation, suspension, audit records and rollback.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import asyncpg
import pytest
from fastapi.testclient import TestClient

from tests.integration.auth_support import (
    PASSWORD,
    Infra,
    audit_actions,
    login,
    signup,
    unique_email,
)
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.mgmt_support import Org, new_org, org_client, owner_sql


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
    with org_client(infra) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member"))


async def _invitation(owner_conn: asyncpg.Connection, org: Org, invitation_id: str) -> Any:
    rows = await owner_sql(
        owner_conn,
        "SELECT accepted_at, accepted_by, revoked_at, token_hash FROM invitations WHERE id = $1",
        uuid.UUID(invitation_id),
        tenant=org.tenant_id,
    )
    return rows[0]


# ================================================================== create / list


async def test_create_returns_token_once_and_stores_only_its_hash(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email("new")
    resp = org.invite("owner", email.upper(), "member")
    assert resp.status_code == 201, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    token, invitation = body["token"], body["invitation"]
    assert invitation["email"] == email  # normalized
    assert invitation["role"] == "member"
    assert invitation["status"] == "pending"
    assert invitation["invited_by"] == str(org["owner"].user_id)
    row = await _invitation(owner_conn, org, invitation["id"])
    assert bytes(row["token_hash"]) == hashlib.sha256(token.encode()).digest()
    assert token.encode() not in bytes(row["token_hash"])
    listing = org.get("/v1/invitations", "owner").json()
    assert [i["id"] for i in listing["items"]] == [invitation["id"]]
    assert token not in json.dumps(listing)
    assert "token" not in listing["items"][0]
    audited = await audit_actions(owner_conn, org.tenant_id, action="invitation.created")
    assert json.loads(audited[-1]["details"])["email"] == email
    assert token not in str(audited)


async def _denial_reasons(owner_conn: asyncpg.Connection, org: Org, who: str) -> list[str]:
    rows = await audit_actions(owner_conn, org.tenant_id, action="authz.denied",
                               actor_id=org[who].user_id)  # fmt: skip
    return [json.loads(r["details"])["reason"] for r in rows]


async def test_role_boundaries_for_invitations(org: Org, owner_conn: asyncpg.Connection) -> None:
    assert org.invite("admin", unique_email(), "owner").status_code == 403  # above admin
    # Refused by the service policy itself (audited), not only by the 0009/0006 backstop.
    assert await _denial_reasons(owner_conn, org, "admin") == ["insufficient_authority"]
    assert org.invite("admin", unique_email(), "admin").status_code == 201  # at own rank
    assert org.invite("owner", unique_email(), "owner").status_code == 201
    assert org.invite("member", unique_email(), "viewer").status_code == 403  # no members:manage
    assert org.invite("owner", unique_email(), "superuser").status_code == 422  # unknown role
    assert org.invite("owner", unique_email(), "Owner").status_code == 422  # malformed
    assert org.invite("owner", "not-an-email", "member").status_code == 422
    resp = org.post("/v1/invitations", "owner", json={"email": unique_email(), "role": "member",
                                                       "token": "x"})  # fmt: skip
    assert resp.status_code == 422  # unknown fields rejected


def test_duplicates_conflict(org: Org) -> None:
    assert org.invite("owner", org["member"].email, "viewer").status_code == 409  # member
    email = unique_email()
    assert org.invite("owner", email, "member").status_code == 201
    assert org.invite("admin", email, "viewer").status_code == 409  # pending invitation


def test_listing_filters_and_paginates(org: Org) -> None:
    created = [org.invite("owner", unique_email(), "viewer").json()["invitation"]["id"]
               for _ in range(5)]  # fmt: skip
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2, "status": "all"}
        if cursor:
            params["cursor"] = cursor
        page = org.get("/v1/invitations", "owner", params=params).json()
        assert len(page["items"]) <= 2
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert set(created) <= set(seen)
    assert len(seen) == len(set(seen))  # no duplicates across pages
    assert org.get("/v1/invitations", "owner", params={"status": "accepted"}).json()["items"]
    for bad in ({"limit": 0}, {"limit": 101}, {"status": "weird"}, {"cursor": "!!!"},
                {"cursor": "WyJub3QtYS11dWlkIl0"}):  # fmt: skip
        assert org.get("/v1/invitations", "owner", params=bad).status_code == 422, bad


# ================================================================== accept


async def test_new_user_accepts_and_gets_a_session_in_that_tenant(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email("joiner")
    created = org.invite("admin", email, "developer").json()
    resp = org.accept(created["token"], full_name="Joiner")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["tenant"] == {"id": str(org.tenant_id), "slug": org.slug, "name": "Test Org",
                              "role": "developer"}  # fmt: skip
    assert body["user"]["email"] == email
    assert body["user"]["full_name"] == "Joiner"
    me = org.client.get("/v1/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.json()["role"] == "developer"
    assert login(org.client, email).status_code == 200  # the account really exists
    row = await _invitation(owner_conn, org, created["invitation"]["id"])
    assert row["accepted_at"] is not None
    assert str(row["accepted_by"]) == body["user"]["id"]
    audited = await audit_actions(owner_conn, org.tenant_id, action="invitation.accepted")
    details = json.loads(audited[-1]["details"])
    assert details["new_user"] is True
    assert details["role"] == "developer"
    assert str(audited[-1]["actor_id"]) == body["user"]["id"]
    status = org.get("/v1/invitations", "owner", params={"status": "accepted"}).json()
    assert created["invitation"]["id"] in [i["id"] for i in status["items"]]


async def test_replay_is_rejected_and_audited(org: Org, owner_conn: asyncpg.Connection) -> None:
    created = org.invite("owner", unique_email(), "viewer").json()
    assert org.accept(created["token"]).status_code == 200
    replay = org.accept(created["token"])
    assert replay.status_code == 400
    assert replay.json()["detail"] == "Invalid or expired invitation"
    failures = await audit_actions(owner_conn, None, action="invitation.accept_failed")
    assert any(json.loads(r["details"]).get("reason") == "not_pending" for r in failures)


def test_bad_tokens_get_one_generic_answer(org: Org) -> None:
    for token in ("x", "A" * 43, "A" * 44, "../../etc", "' OR 1=1 --"):
        resp = org.accept(token)
        assert resp.status_code == 400, token
        assert resp.json()["detail"] == "Invalid or expired invitation"
    assert org.client.post("/v1/invitations/accept", json={"password": PASSWORD}).status_code == 422
    assert org.accept("A" * 65).status_code == 422  # over the schema bound


async def test_expired_invitation_is_rejected_then_superseded(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email("late")
    created = org.invite("owner", email, "member").json()
    await owner_sql(
        owner_conn,
        "UPDATE invitations SET created_at = now() - interval '2 days', "
        "expires_at = now() - interval '1 day' WHERE id = $1",
        uuid.UUID(created["invitation"]["id"]),
        tenant=org.tenant_id,
    )
    assert org.accept(created["token"]).status_code == 400
    expired = org.get("/v1/invitations", "owner", params={"status": "expired"}).json()
    assert created["invitation"]["id"] in [i["id"] for i in expired["items"]]
    # Re-inviting supersedes the expired one (it would otherwise hold the unique index).
    again = org.invite("owner", email, "member")
    assert again.status_code == 201, again.text
    revoked = await audit_actions(owner_conn, org.tenant_id, action="invitation.revoked")
    assert json.loads(revoked[-1]["details"])["reason"] == "expired_superseded"
    assert org.accept(created["token"]).status_code == 400  # old token still dead
    assert org.accept(again.json()["token"]).status_code == 200


def test_existing_account_must_prove_its_password(org: Org, infra: Infra) -> None:
    with org_client(infra, ip="203.0.113.41") as other:
        elsewhere = signup(other)
    email = elsewhere["user"]["email"]
    created = org.invite("owner", email, "viewer").json()
    wrong = org.accept(created["token"], password="definitely the wrong password")
    assert wrong.status_code == 401
    right = org.accept(created["token"])  # its existing password
    assert right.status_code == 200, right.text
    body = right.json()
    assert body["user"]["id"] == elsewhere["user"]["id"]
    assert {t["id"] for t in body["tenants"]} == {str(org.tenant_id), elsewhere["tenant"]["id"]}


def test_new_account_password_policy(org: Org, owner_conn: asyncpg.Connection) -> None:
    email = unique_email()
    created = org.invite("owner", email, "viewer").json()
    assert org.accept(created["token"], password="short").status_code == 422
    assert login(org.client, email).status_code == 401  # nothing was created
    assert org.accept(created["token"]).status_code == 200  # still pending, still usable


async def test_revocation(org: Org, infra: Infra, owner_conn: asyncpg.Connection) -> None:
    created = org.invite("owner", unique_email(), "member").json()
    path = f"/v1/invitations/{created['invitation']['id']}"
    assert org.delete(path, "member").status_code == 403
    assert org.delete(path, "admin").status_code == 204
    assert org.delete(path, "admin").status_code == 204  # idempotent
    assert org.accept(created["token"]).status_code == 400
    accepted = org.invite("owner", unique_email(), "viewer").json()
    assert org.accept(accepted["token"]).status_code == 200
    assert org.delete(f"/v1/invitations/{accepted['invitation']['id']}", "owner").status_code == 409
    owner_invite = org.invite("owner", unique_email(), "owner").json()
    owner_path = f"/v1/invitations/{owner_invite['invitation']['id']}"
    assert org.delete(owner_path, "admin").status_code == 403  # admin can't touch owner invites
    assert "insufficient_authority" in await _denial_reasons(owner_conn, org, "admin")
    assert org.delete(owner_path, "owner").status_code == 204
    assert org.delete(f"/v1/invitations/{uuid.uuid4()}", "owner").status_code == 404
    with org_client(infra, ip="203.0.113.42") as other:
        foreign = new_org(other, with_roles=("owner",))
        foreign_invite = foreign.invite("owner", unique_email(), "member").json()
    # Another tenant's invitation is indistinguishable from a missing one.
    foreign_path = f"/v1/invitations/{foreign_invite['invitation']['id']}"
    assert org.delete(foreign_path, "owner").status_code == 404
    listing = org.get("/v1/invitations", "owner", params={"status": "all", "limit": 100}).json()
    assert foreign_invite["invitation"]["id"] not in [i["id"] for i in listing["items"]]


async def test_removed_member_rejoins_with_the_invited_role_only(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    dev = org.join("developer", label="dev2")
    key = org.api_key("viewer", who="dev2")
    assert org.delete(f"/v1/members/{dev.membership_id}", "owner").status_code == 204
    assert org.get("/v1/tenant", {"X-API-Key": key["secret"]}).status_code == 401
    created = org.invite("owner", dev.email, "viewer").json()
    rejoined = org.accept(created["token"])
    assert rejoined.status_code == 200, rejoined.text
    assert rejoined.json()["tenant"]["role"] == "viewer"  # the invitation's role, not the old one
    assert org.membership_id(dev.user_id) == dev.membership_id  # same row reactivated
    assert org.get("/v1/tenant", {"X-API-Key": key["secret"]}).status_code == 401  # keys stay dead
    audited = await audit_actions(owner_conn, org.tenant_id, action="invitation.accepted")
    assert json.loads(audited[-1]["details"])["rejoined"] is True


def test_already_active_member_cannot_accept_again(org: Org) -> None:
    created = org.invite("owner", unique_email(), "viewer").json()
    first = org.accept(created["token"])
    assert first.status_code == 200
    # A second invitation can't even be created for an active member.
    assert org.invite("owner", first.json()["user"]["email"], "member").status_code == 409


async def test_suspended_tenant_rejects_acceptance(
    org: Org, owner_conn: asyncpg.Connection
) -> None:
    created = org.invite("owner", unique_email(), "viewer").json()
    await owner_sql(owner_conn, "UPDATE tenants SET status = 'suspended' WHERE id = $1",
                    org.tenant_id, tenant=org.tenant_id)  # fmt: skip
    try:
        assert org.accept(created["token"]).status_code == 403
        row = await _invitation(owner_conn, org, created["invitation"]["id"])
        assert row["accepted_at"] is None  # rolled back: still pending
    finally:
        await owner_sql(owner_conn, "UPDATE tenants SET status = 'active' WHERE id = $1",
                        org.tenant_id, tenant=org.tenant_id)  # fmt: skip


async def test_audit_failure_rolls_back_the_whole_acceptance(
    infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    with org_client(infra, ip="203.0.113.43", raise_server_exceptions=False) as c:
        org = new_org(c, with_roles=("owner",))
        email = unique_email()
        created = org.invite("owner", email, "member").json()
        identity = c.app.state.identity  # type: ignore[attr-defined]
        original = identity.audit.record

        async def failing(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("audit store down")

        identity.audit.record = failing
        try:
            resp = org.accept(created["token"])
        finally:
            identity.audit.record = original
        assert resp.status_code == 500
        row = await _invitation(owner_conn, org, created["invitation"]["id"])
        assert row["accepted_at"] is None
        assert row["accepted_by"] is None
        assert login(c, email).status_code == 401  # the user row was rolled back too
        assert org.accept(created["token"]).status_code == 200  # and it is still usable


def test_concurrent_acceptance_has_exactly_one_winner(org: Org, infra: Infra) -> None:
    created = org.invite("owner", unique_email(), "viewer").json()
    results: list[int] = []
    barrier = threading.Barrier(3)

    def attempt(n: int) -> None:
        # Each attempt has its own app, pool and event loop: genuinely concurrent requests.
        with org_client(infra, ip=f"203.0.113.{50 + n}") as c:
            barrier.wait()
            r = c.post("/v1/invitations/accept",
                       json={"token": created["token"], "password": PASSWORD})  # fmt: skip
            results.append(r.status_code)

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(200) == 1, results
    assert all(code in {200, 400, 409} for code in results), results


def test_acceptance_is_rate_limited_per_ip(infra: Infra) -> None:
    with org_client(infra, ip="203.0.113.45", rate_limit_invitation_accept_per_window=2) as c:
        org = new_org(c, with_roles=("owner",))
        codes = [org.accept("A" * 43).status_code for _ in range(3)]
    assert codes == [400, 400, 429]


def test_api_keys_cannot_manage_invitations(org: Org) -> None:
    secret = org.api_key("developer")["secret"]
    headers = {"X-API-Key": secret}
    body = {"email": unique_email(), "role": "viewer"}
    assert org.post("/v1/invitations", headers, json=body).status_code == 403
    assert org.get("/v1/invitations", headers).status_code == 403
    assert org.delete(f"/v1/invitations/{uuid.uuid4()}", headers).status_code == 403
