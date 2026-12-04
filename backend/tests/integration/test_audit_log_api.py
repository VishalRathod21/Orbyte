"""Step 7: ``GET /v1/audit-log``: authorization, tenant isolation, filters, pagination, input."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.integration.auth_support import Infra, login, unique_email
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.mgmt_support import Org, key_headers, new_org, org_client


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
    return new_org(client, with_roles=("owner", "admin", "developer", "viewer"))


def _all(org: Org, who: str, **params: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor = None
    while True:
        query = {"limit": 3, **params}
        if cursor:
            query["cursor"] = cursor
        resp = org.get("/v1/audit-log", who, params=query)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        items += data["items"]
        cursor = data["next_cursor"]
        if not cursor:
            return items


def test_only_owner_and_admin_sessions_read_the_audit_log(org: Org) -> None:
    for role in ("owner", "admin"):
        assert org.get("/v1/audit-log", role).status_code == 200
    for role in ("developer", "viewer"):
        assert org.get("/v1/audit-log", role).status_code == 403
    secret = org.api_key("developer")["secret"]
    assert org.get("/v1/audit-log", key_headers(secret)).status_code == 403  # U6


def test_entries_are_newest_first_complete_and_paginated(org: Org) -> None:
    org.api_key("viewer")
    items = _all(org, "owner")
    assert len(items) == len({i["id"] for i in items})  # no duplicates across pages
    stamps = [(i["created_at"], i["id"]) for i in items]
    assert stamps == sorted(stamps, reverse=True)
    actions = {i["action"] for i in items}
    assert {
        "auth.signup",
        "invitation.created",
        "invitation.accepted",
        "api_key.created",
    } <= actions
    entry = next(i for i in items if i["action"] == "invitation.accepted")
    assert set(entry) == {
        "id", "created_at", "actor_type", "actor_id", "session_id", "action", "resource_type",
        "resource_id", "outcome", "request_id", "ip", "user_agent", "details",
    }  # fmt: skip
    assert entry["ip"] == "203.0.113.40"
    assert entry["request_id"]


def test_filters(org: Org) -> None:
    viewer = org["viewer"]
    org.get("/v1/audit-log", "viewer")  # a denial (independent transaction)
    denied = _all(org, "owner", outcome="denied")
    assert denied
    assert {i["outcome"] for i in denied} == {"denied"}
    assert any(i["actor_id"] == str(viewer.user_id) for i in denied)
    by_action = _all(org, "owner", action="invitation.accepted")
    assert len(by_action) == 3
    assert {i["action"] for i in by_action} == {"invitation.accepted"}
    by_actor = _all(org, "owner", actor_id=str(viewer.user_id))
    assert by_actor
    assert {i["actor_id"] for i in by_actor} == {str(viewer.user_id)}
    by_resource = _all(org, "owner", resource_type="invitation")
    assert by_resource
    assert {i["resource_type"] for i in by_resource} == {"invitation"}
    one = by_resource[0]
    exact = _all(org, "owner", resource_type="invitation", resource_id=one["resource_id"])
    assert {i["resource_id"] for i in exact} == {one["resource_id"]}
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert _all(org, "owner", **{"from": future}) == []
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    assert len(_all(org, "owner", **{"from": past, "to": future})) == len(_all(org, "owner"))


def test_other_tenants_and_tenantless_events_are_invisible(org: Org, infra: Infra) -> None:
    with org_client(infra, ip="203.0.113.61") as c:
        other = new_org(c, with_roles=("owner",))
        other.invite("owner", unique_email(), "viewer")
    login(org.client, unique_email("ghost"))  # tenant-less auth.login.failed row
    mine = _all(org, "owner")
    assert {i["action"] for i in mine}.isdisjoint({"auth.login.failed"})
    other_actor = str(other["owner"].user_id)
    assert all(i["actor_id"] != other_actor for i in mine)
    theirs = {i["id"] for i in _all(other, "owner")}
    assert theirs.isdisjoint({i["id"] for i in mine})


def test_malformed_queries_are_rejected(org: Org) -> None:
    now = datetime.now(UTC)
    bad: list[dict[str, Any]] = [
        {"limit": 0},
        {"limit": 101},
        {"cursor": "not-a-cursor"},
        {"cursor": "WyJ4Il0"},  # ["x"]: wrong arity
        {"cursor": "WyIyMDI2LTAxLTAxVDAwOjAwOjAwIiwgIngiXQ"},  # naive time, bad id
        {"action": "Auth.Login"},
        {"action": "a" * 101},
        {"action": "nodot"},
        {"outcome": "maybe"},
        {"actor_id": "not-a-uuid"},
        {"resource_type": "Bad-Type"},
        {"resource_id": "x" * 129},
        {"from": "yesterday"},
        {"from": "2030-01-01T00:00:00"},  # naive
        {"from": now.isoformat(), "to": (now - timedelta(hours=1)).isoformat()},
    ]
    for params in bad:
        assert org.get("/v1/audit-log", "owner", params=params).status_code == 422, params


def test_audit_entries_never_contain_secrets(org: Org) -> None:
    created = org.api_key("viewer")
    invite = org.invite("owner", unique_email(), "viewer").json()
    dump = json.dumps(_all(org, "owner"))
    assert created["secret"] not in dump
    assert invite["token"] not in dump
    assert "$argon2" not in dump
    assert "key_hash" not in dump
    assert "token_hash" not in dump


def test_unknown_cursor_position_is_harmless(org: Org) -> None:
    # A forged (well-formed) cursor only moves the window inside the caller's own tenant.
    from nexus.core.pagination import encode_cursor

    cursor = encode_cursor(datetime.now(UTC).isoformat(), str(uuid.uuid4()))
    resp = org.get("/v1/audit-log", "owner", params={"cursor": cursor})
    assert resp.status_code == 200
    assert {i["id"] for i in resp.json()["items"]} <= {i["id"] for i in _all(org, "owner")}
