"""Support for authentication API integration tests (real Postgres, Redis, broker, S3)."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg
import redis
from fastapi.testclient import TestClient

from nexus.core.config import Settings
from nexus.main import create_app
from tests.integration.conftest import PostgresInfo, S3Info, s3_settings

PASSWORD = "correct horse battery staple"
AUTH_REDIS_DB = 3  # dedicated DB, flushed per test, so rate-limit state never leaks


@dataclass
class Infra:
    pg: PostgresInfo
    s3: S3Info
    redis_url: str
    rabbitmq_url: str

    def settings(self, **overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "database_url": self.pg.app_url,
            "redis_url": f"{self.redis_url}/{AUTH_REDIS_DB}",
            "celery_broker_url": self.rabbitmq_url,
            "celery_result_backend": f"{self.redis_url}/1",
            "signup_enabled": True,
            "auth_cookie_secure": False,
            "auth_allowed_origins": "http://testserver,https://testserver",
            # Generous defaults; dedicated tests lower them.
            "rate_limit_login_ip_per_minute": 10_000,
            "rate_limit_login_pair_free_failures": 1_000,
            "rate_limit_login_email_failures_per_hour": 10_000,
            "rate_limit_signup_per_hour": 10_000,
            "rate_limit_invitation_accept_per_window": 10_000,
            # Redis/broker connect budget. Production keeps 3 s; on a loaded Windows + Docker
            # Desktop host a fresh app's first Redis connect was seen to exceed 3 s (redis-py
            # "Timeout connecting to server" -> correct fail-closed 503 at test setup).
            "readiness_timeout_seconds": 10,
        }
        values.update(overrides)
        return s3_settings(self.s3, **values)

    def flush_redis(self) -> None:
        client = redis.Redis.from_url(f"{self.redis_url}/{AUTH_REDIS_DB}")
        try:
            client.flushdb()
        finally:
            client.close()


@contextmanager
def app_client(
    settings: Settings, *, base_url: str = "http://testserver", client_ip: str = "203.0.113.10"
) -> Iterator[TestClient]:
    with TestClient(create_app(settings), base_url=base_url, client=(client_ip, 50000)) as c:
        yield c


def unique_slug(label: str = "org") -> str:
    return f"{label}-{secrets.token_hex(4)}"


def unique_email(label: str = "user") -> str:
    return f"{label}-{secrets.token_hex(4)}@example.com"


def csrf_cookie_name(client: TestClient) -> str:
    names = [n for n in client.cookies if n.endswith("nexus_csrf")]
    assert names, "no CSRF cookie set"
    return str(names[0])


def replace_cookie(client: TestClient, name: str, value: str) -> None:
    """Overwrite a cookie in place (same domain/path), like a tampering or stale browser jar."""
    jar = client.cookies.jar
    existing = [c for c in jar if c.name == name]
    assert existing, f"cookie {name} not present"
    domain, path = existing[0].domain, existing[0].path
    for cookie in existing:
        jar.clear(cookie.domain, cookie.path, cookie.name)
    client.cookies.set(name, value, domain=domain, path=path)


def copy_cookies(source: TestClient, target: TestClient) -> None:
    for cookie in source.cookies.jar:
        target.cookies.set(cookie.name, cookie.value or "", domain=cookie.domain, path=cookie.path)


def csrf_headers(client: TestClient, **extra: str) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies[csrf_cookie_name(client)], **extra}


def signup(
    client: TestClient, *, email: str | None = None, slug: str | None = None,
    password: str = PASSWORD,
) -> dict[str, Any]:  # fmt: skip
    resp = client.post("/v1/auth/signup", json={
        "email": email or unique_email(), "password": password, "full_name": "Test User",
        "organization_name": "Test Org", "organization_slug": slug or unique_slug(),
    })  # fmt: skip
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def login(client: TestClient, email: str, password: str = PASSWORD, **body: Any) -> Any:
    return client.post("/v1/auth/login", json={"email": email, "password": password, **body})


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def audit_actions(
    owner_conn: asyncpg.Connection, tenant_id: Any | None, **filters: Any
) -> list[asyncpg.Record]:
    """Read audit rows as the owner. NULL-tenant rows require lifting FORCE (rolled back)."""
    tx = owner_conn.transaction()
    await tx.start()
    try:
        if tenant_id is None:
            await owner_conn.execute("ALTER TABLE audit_log NO FORCE ROW LEVEL SECURITY")
            rows = await owner_conn.fetch(
                "SELECT action, outcome, details::text AS details, tenant_id, actor_type "
                "FROM audit_log WHERE tenant_id IS NULL ORDER BY created_at"
            )
        else:
            await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant_id))
            rows = await owner_conn.fetch(
                "SELECT action, outcome, details::text AS details, tenant_id, actor_type, "
                "actor_id, session_id FROM audit_log ORDER BY created_at"
            )
    finally:
        await tx.rollback()
    return [r for r in rows if all(r[k] == v for k, v in filters.items())]
