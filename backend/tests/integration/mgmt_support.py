"""Support for step-7 management API tests: organizations built through the real HTTP flows.

Members join through ``POST /v1/invitations`` + ``POST /v1/invitations/accept``, the same path
production uses, so every test also exercises invitation acceptance and migration 0009.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import httpx
from fastapi.testclient import TestClient

from nexus.main import create_app
from tests.integration.auth_support import (
    PASSWORD,
    Infra,
    bearer,
    signup,
    unique_email,
)

ROLES = ("owner", "admin", "developer", "member", "approver", "viewer")


@dataclass
class Account:
    token: str
    user_id: uuid.UUID
    email: str
    membership_id: uuid.UUID
    role: str

    @property
    def headers(self) -> dict[str, str]:
        return bearer(self.token)


@dataclass
class Org:
    client: TestClient
    tenant_id: uuid.UUID
    slug: str
    accounts: dict[str, Account] = field(default_factory=dict)

    def __getitem__(self, role: str) -> Account:
        return self.accounts[role]

    def get(self, path: str, who: str | dict[str, str], **kw: Any) -> httpx.Response:
        resp: httpx.Response = self.client.get(path, headers=self._h(who), **kw)
        return resp

    def post(self, path: str, who: str | dict[str, str], **kw: Any) -> httpx.Response:
        resp: httpx.Response = self.client.post(path, headers=self._h(who), **kw)
        return resp

    def patch(self, path: str, who: str | dict[str, str], **kw: Any) -> httpx.Response:
        resp: httpx.Response = self.client.patch(path, headers=self._h(who), **kw)
        return resp

    def delete(self, path: str, who: str | dict[str, str], **kw: Any) -> httpx.Response:
        resp: httpx.Response = self.client.delete(path, headers=self._h(who), **kw)
        return resp

    def _h(self, who: str | dict[str, str]) -> dict[str, str]:
        return who if isinstance(who, dict) else self.accounts[who].headers

    # -------------------------------------------------------------- flows

    def invite(self, who: str, email: str, role: str) -> httpx.Response:
        return self.post("/v1/invitations", who, json={"email": email, "role": role})

    def accept(self, token: str, password: str = PASSWORD, **body: Any) -> httpx.Response:
        resp: httpx.Response = self.client.post(
            "/v1/invitations/accept", json={"token": token, "password": password, **body}
        )
        return resp

    def join(self, role: str, *, inviter: str = "owner", label: str | None = None) -> Account:
        email = unique_email(label or role)
        created = self.invite(inviter, email, role)
        assert created.status_code == 201, created.text
        accepted = self.accept(created.json()["token"], full_name=f"{role} user")
        assert accepted.status_code == 200, accepted.text
        body = accepted.json()
        account = Account(
            token=body["access_token"],
            user_id=uuid.UUID(body["user"]["id"]),
            email=email,
            membership_id=self.membership_id(uuid.UUID(body["user"]["id"])),
            role=role,
        )
        self.accounts[label or role] = account
        return account

    def membership_id(self, user_id: uuid.UUID) -> uuid.UUID:
        cursor = None
        while True:
            params: dict[str, Any] = {"status": "all", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self.get("/v1/members", "owner", params=params).json()
            for item in page["items"]:
                if item["user"]["id"] == str(user_id):
                    return uuid.UUID(item["membership_id"])
            cursor = page["next_cursor"]
            assert cursor, "member not found"

    def api_key(
        self, role: str = "developer", *, who: str = "owner", name: str = "ci"
    ) -> dict[str, Any]:
        resp = self.post("/v1/api-keys", who, json={"name": name, "role": role})
        assert resp.status_code == 201, resp.text
        data: dict[str, Any] = resp.json()
        return data


def new_org(client: TestClient, *, with_roles: tuple[str, ...] = ROLES) -> Org:
    body = signup(client)
    org = Org(client, uuid.UUID(body["tenant"]["id"]), body["tenant"]["slug"])
    owner_id = uuid.UUID(body["user"]["id"])
    org.accounts["owner"] = Account(
        body["access_token"], owner_id, body["user"]["email"], uuid.uuid4(), "owner"
    )
    org.accounts["owner"].membership_id = org.membership_id(owner_id)
    for role in with_roles:
        if role != "owner":
            org.join(role)
    return org


@contextmanager
def org_client(
    infra: Infra,
    ip: str = "203.0.113.40",
    *,
    raise_server_exceptions: bool = True,
    **overrides: Any,
) -> Iterator[TestClient]:
    """A fresh app (own container, own event loop) against the shared test infrastructure."""
    app = create_app(infra.settings(**overrides))
    with TestClient(app, client=(ip, 50000), raise_server_exceptions=raise_server_exceptions) as c:
        yield c


def key_headers(secret: str) -> dict[str, str]:
    return {"X-API-Key": secret}


async def owner_sql(owner_conn: asyncpg.Connection, sql: str, *args: Any, tenant: Any) -> Any:
    """Run SQL as the migration role inside the tenant's RLS context (one transaction)."""
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant))
        return await owner_conn.fetch(sql, *args)
