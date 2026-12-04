"""M1 closeout: secrets never reach logs, error bodies or the audit trail (plan §18.8, ADR-0013).

Drives every credential-bearing flow through the real app, captures ALL log output (structlog to
stdout and the stdlib records), and searches it for each secret that was handled.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import asyncpg
import pytest
from fastapi.testclient import TestClient

from nexus.core.config import Settings
from tests.integration.auth_support import (
    PASSWORD,
    Infra,
    csrf_headers,
    login,
    unique_email,
)
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.mgmt_support import key_headers, new_org, org_client, owner_sql

NEW_PASSWORD = "a rotated passphrase nobody should log"
WRONG_PASSWORD = "an attacker's guess at the password"


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


def _cookie(client: TestClient, suffix: str) -> str:
    return next(c.value or "" for c in client.cookies.jar if c.name.endswith(suffix))


async def test_no_secret_reaches_logs_responses_or_audit(
    infra: Infra,
    owner_conn: asyncpg.Connection,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    secrets_seen: dict[str, str] = {"password": PASSWORD, "new_password": NEW_PASSWORD,
                                    "wrong_password": WRONG_PASSWORD}  # fmt: skip
    bodies: list[str] = []
    settings: Settings = infra.settings()
    with caplog.at_level("DEBUG"), org_client(infra, ip="203.0.113.95") as client:
        org = new_org(client, with_roles=("owner",))
        owner = org["owner"]
        secrets_seen["access_token"] = owner.token
        secrets_seen["refresh_cookie"] = _cookie(client, "nexus_refresh")
        secrets_seen["csrf_token"] = _cookie(client, "nexus_csrf")
        # Failed and successful logins, refresh, password change, logout.
        bodies.append(login(client, owner.email, WRONG_PASSWORD).text)
        relogin = login(client, owner.email)
        secrets_seen["access_token_2"] = relogin.json()["access_token"]
        refreshed = client.post("/v1/auth/refresh", headers=csrf_headers(client))
        assert refreshed.status_code == 200
        secrets_seen["access_token_3"] = refreshed.json()["access_token"]
        bodies.append(
            client.post(
                "/v1/me/password",
                headers=owner.headers,
                json={"current_password": WRONG_PASSWORD, "new_password": NEW_PASSWORD},
            ).text
        )
        # Invitation: created, a forged accept, then accepted for real.
        invitation = org.invite("owner", unique_email("invitee"), "member").json()
        secrets_seen["invitation_token"] = invitation["token"]
        token = invitation["token"]
        forged = token[:-1] + ("B" if token.endswith("A") else "A")  # always a different token
        assert forged != token
        bodies.append(org.accept(forged).text)
        accepted = org.accept(invitation["token"])
        assert accepted.status_code == 200
        bodies.append(accepted.text.replace(accepted.json()["access_token"], ""))
        # API key: created, used, used wrongly, revoked, used after revocation.
        created = org.api_key("viewer")
        secrets_seen["api_key_secret"] = created["secret"]
        assert org.get("/v1/members", key_headers(created["secret"])).status_code == 200
        bodies.append(org.get("/v1/members", key_headers(created["secret"] + "x")).text)
        org.delete(f"/v1/api-keys/{created['api_key']['id']}", "owner")
        bodies.append(org.get("/v1/members", key_headers(created["secret"])).text)
        bodies.append(client.post("/v1/auth/logout", headers=csrf_headers(client)).text)
        audit = await owner_sql(
            owner_conn, "SELECT details::text AS d, user_agent FROM audit_log", tenant=org.tenant_id
        )
    secrets_seen["jwt_signing_key"] = settings.jwt_signing_key.get_secret_value()
    secrets_seen["csrf_secret"] = settings.csrf_secret.get_secret_value()

    captured = capsys.readouterr()
    haystacks: dict[str, str] = {
        "stdout": captured.out,
        "stderr": captured.err,
        "log_records": "\n".join(
            r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in caplog.records
        ),
        "error_bodies": "\n".join(bodies),
        "audit_details": "\n".join(str(dict(r)) for r in audit),
    }
    assert any("auth.login.failed" in h or "http_request" in h for h in haystacks.values())
    leaks: list[tuple[str, str]] = [
        (name, where)
        for name, secret in secrets_seen.items()
        if secret
        for where, text in haystacks.items()
        if secret in text
    ]
    assert leaks == []


def test_settings_never_render_secrets(infra: Infra) -> None:
    settings = infra.settings()
    rendered = repr(settings) + str(settings) + json.dumps(settings.model_dump(mode="json"))
    for secret in (
        settings.jwt_signing_key.get_secret_value(),
        settings.csrf_secret.get_secret_value(),
        settings.database_url.get_secret_value(),
        settings.redis_url.get_secret_value(),
    ):
        assert secret not in rendered
