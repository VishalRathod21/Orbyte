"""Authentication endpoints end-to-end: real PostgreSQL (RLS), Redis, broker and S3."""

from __future__ import annotations

import json
import statistics
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import asyncpg
import jwt
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from nexus.core.security.csrf import CsrfError, CsrfTokens
from nexus.core.security.keys import generate_ed25519_keypair
from nexus.core.security.tokens import AccessTokenClaims, AccessTokenCodec
from nexus.main import create_app
from nexus.modules.identity.deps import PrincipalDep, require
from nexus.modules.retention.policy import email_pseudonym
from tests.conftest import TEST_CSRF_SECRET, TEST_JWT_KEYPAIR
from tests.integration.auth_support import (
    PASSWORD,
    Infra,
    app_client,
    audit_actions,
    bearer,
    copy_cookies,
    csrf_headers,
    login,
    replace_cookie,
    signup,
    unique_email,
    unique_slug,
)
from tests.integration.conftest import PostgresInfo, S3Info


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
    app = create_app(infra.settings())

    # Depends ONLY on principal resolution (no extra DB reads), so tests prove the per-request
    # session/user/membership/tenant checks themselves, not some endpoint's own re-checks.
    @app.get("/v1/_probe/principal")
    async def probe(principal: PrincipalDep) -> dict[str, str]:
        return {"role": principal.role}

    with TestClient(app, client=("203.0.113.10", 50000)) as c:
        yield c


def principal_ok(client: TestClient, token: str) -> int:
    return int(client.get("/v1/_probe/principal", headers=bearer(token)).status_code)


async def _owner_update(
    owner_conn: asyncpg.Connection, sql: str, *args: Any, tenant: Any = None, user: Any = None
) -> None:
    async with owner_conn.transaction():
        await owner_conn.execute(
            "SELECT set_config('app.tenant_id', $1, true), set_config('app.user_id', $2, true)",
            str(tenant or ""),
            str(user or ""),
        )
        await owner_conn.execute(sql, *args)


MEMBER_ROLE = "00000000-0000-7000-8000-000000000104"
VIEWER_ROLE = "00000000-0000-7000-8000-000000000106"


async def add_member_and_login(
    infra: Infra,
    owner_conn: asyncpg.Connection,
    client: TestClient,
    owner_body: dict[str, Any],
    role_id: str = MEMBER_ROLE,
) -> dict[str, Any]:
    """A second user joins the owner's tenant (owner keeps the org) and logs in there with
    ``client``. Returns the member's session body."""
    email = unique_email("member")
    with app_client(infra.settings()) as other:
        member = signup(other, email=email)
    tenant = uuid.UUID(owner_body["tenant"]["id"])
    await _owner_update(
        owner_conn,
        "INSERT INTO memberships (id, tenant_id, user_id, role_id) "
        "VALUES (gen_random_uuid(), $1, $2, $3::uuid)",
        tenant,
        uuid.UUID(member["user"]["id"]),
        role_id,
        tenant=tenant,
    )
    resp = login(client, email, tenant_slug=owner_body["tenant"]["slug"])
    assert resp.status_code == 200, resp.text
    session: dict[str, Any] = resp.json()
    return session


# =============================================================================== signup


def test_signup_disabled_by_default(infra: Infra) -> None:
    with app_client(infra.settings(signup_enabled=False)) as c:
        resp = c.post(
            "/v1/auth/signup",
            json={
                "email": unique_email(),
                "password": PASSWORD,
                "organization_name": "X",
                "organization_slug": unique_slug(),
            },
        )
    assert resp.status_code == 404


def test_signup_issues_session_without_exposing_refresh_token(client: TestClient) -> None:
    body = signup(client)
    assert set(body) == {
        "access_token",
        "token_type",
        "expires_in",
        "csrf_token",
        "user",
        "tenant",
        "tenants",
    }
    assert body["tenant"]["role"] == "owner"
    assert "refresh" not in json.dumps(body).lower()
    assert client.get("/v1/me", headers=bearer(body["access_token"])).status_code == 200


def test_cookie_flags_local(client: TestClient) -> None:
    resp = client.post(
        "/v1/auth/signup",
        json={
            "email": unique_email(),
            "password": PASSWORD,
            "organization_name": "Org",
            "organization_slug": unique_slug(),
        },
    )
    cookies = {c.split("=", 1)[0]: c.lower() for c in resp.headers.get_list("set-cookie")}
    refresh, csrf = cookies["nexus_refresh"], cookies["nexus_csrf"]
    assert "httponly" in refresh
    assert "samesite=strict" in refresh
    assert "path=/v1/auth" in refresh
    assert "httponly" not in csrf
    assert "samesite=strict" in csrf
    assert "path=/" in csrf
    assert resp.json()["csrf_token"] == client.cookies["nexus_csrf"]


def test_cookie_flags_secure_mode_use_prefixes(infra: Infra) -> None:
    with app_client(infra.settings(auth_cookie_secure=True), base_url="https://testserver") as c:
        resp = c.post(
            "/v1/auth/signup",
            json={
                "email": unique_email(),
                "password": PASSWORD,
                "organization_name": "Org",
                "organization_slug": unique_slug(),
            },
        )
        cookies = {x.split("=", 1)[0]: x.lower() for x in resp.headers.get_list("set-cookie")}
        assert set(cookies) == {"__Secure-nexus_refresh", "__Host-nexus_csrf"}
        assert all("secure" in v for v in cookies.values())
        assert "httponly" in cookies["__Secure-nexus_refresh"]
        # The full refresh flow works with prefixed cookies over HTTPS.
        refreshed = c.post("/v1/auth/refresh", headers=csrf_headers(c))
        assert refreshed.status_code == 200, refreshed.text


def test_duplicate_email_and_slug_conflict(client: TestClient) -> None:
    email, slug = unique_email(), unique_slug()
    signup(client, email=email, slug=slug)
    for payload in (
        {"email": email.upper(), "organization_slug": unique_slug()},
        {"email": unique_email(), "organization_slug": slug},
    ):
        resp = client.post(
            "/v1/auth/signup", json={"password": PASSWORD, "organization_name": "Org", **payload}
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == "Email or organization slug already in use"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("password", "short", 422),
        ("password", "x" * 129, 422),
        ("organization_slug", "admin", 422),
        ("organization_slug", "Bad_Slug", 422),
        ("email", "not-an-email", 422),
    ],
)
def test_signup_validation(client: TestClient, field: str, value: str, code: int) -> None:
    payload = {
        "email": unique_email(),
        "password": PASSWORD,
        "organization_name": "Org",
        "organization_slug": unique_slug(),
        field: value,
    }
    resp = client.post("/v1/auth/signup", json=payload)
    assert resp.status_code == code
    assert value not in resp.text or field != "password"  # passwords are never echoed


# =============================================================================== login


def test_login_success_and_generic_failures(client: TestClient, infra: Infra) -> None:
    email = unique_email()
    signup(client, email=email)
    ok = login(client, email)
    assert ok.status_code == 200
    header = jwt.get_unverified_header(ok.json()["access_token"])
    assert header == {"alg": "EdDSA", "kid": TEST_JWT_KEYPAIR.kid, "typ": "JWT"}
    wrong = login(client, email, "wrong password!!")
    unknown = login(client, unique_email(), PASSWORD)
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()  # identical: no account enumeration
    assert wrong.headers["www-authenticate"] == "Bearer"


async def test_failed_logins_are_audited_without_tenant(
    client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    signup(client, email=email)
    login(client, email, "wrong password!!")
    rows = await audit_actions(owner_conn, None, action="auth.login.failed")
    # Milestone 4.1: a keyed pseudonym of the address (and its domain), never the address.
    secret = client.app.state.identity.settings.csrf_secret.get_secret_value()  # type: ignore[attr-defined]
    pseudonym = email_pseudonym(email, secret)
    assert all("email_domain" not in r["details"] for r in rows)  # closure A.6
    assert any(pseudonym in r["details"] for r in rows)
    assert all(email not in r["details"] for r in rows)
    assert all(r["actor_type"] == "anonymous" for r in rows)
    assert all("wrong password" not in r["details"] for r in rows)


async def test_disabled_user_gets_the_same_generic_error(
    client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    body = signup(client, email=email)
    await _owner_update(
        owner_conn,
        "UPDATE users SET status = 'disabled' WHERE id = $1",
        uuid.UUID(body["user"]["id"]),
        user=body["user"]["id"],
    )
    resp = login(client, email)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid credentials"
    # Existing sessions die immediately too (per-request status check).
    assert principal_ok(client, body["access_token"]) == 401


def test_unknown_user_timing_is_comparable(client: TestClient) -> None:
    email = unique_email()
    signup(client, email=email)

    def median(fn: Any) -> float:
        samples = []
        for _ in range(5):
            start = time.perf_counter()
            fn()
            samples.append(time.perf_counter() - start)
        return statistics.median(samples)

    known = median(lambda: login(client, email, "wrong password!!"))
    unknown = median(lambda: login(client, unique_email(), "wrong password!!"))
    assert 0.4 < unknown / known < 2.5, (known, unknown)


# =============================================================================== tokens / sessions


def test_invalid_tokens_rejected(client: TestClient, infra: Infra) -> None:
    body = signup(client)
    token = body["access_token"]
    head, payload, sig = token.split(".")
    codec = AccessTokenCodec.from_settings(infra.settings())
    claims = codec.decode(token)
    expired = codec.encode(
        AccessTokenClaims.new(
            user_id=claims.subject,
            tenant_id=claims.tenant_id,
            session_id=claims.session_id,
            ttl_seconds=60,
            now=claims.issued_at.replace(year=2020),
        )
    )
    wrong_session = codec.encode(
        AccessTokenClaims.new(
            user_id=claims.subject,
            tenant_id=claims.tenant_id,
            session_id=uuid.uuid4(),
            ttl_seconds=60,
        )
    )
    other_tenant = codec.encode(
        AccessTokenClaims.new(
            user_id=claims.subject,
            tenant_id=uuid.uuid4(),
            session_id=claims.session_id,
            ttl_seconds=60,
        )
    )
    for bad in (
        f"{head}.{payload}.{sig[::-1]}",
        expired,
        wrong_session,
        other_tenant,
        "not-a-jwt",
        "",
    ):
        resp = client.get("/v1/me", headers=bearer(bad))
        assert resp.status_code == 401, bad[:20]
        assert token not in resp.text
    assert client.get("/v1/me").status_code == 401
    assert client.get("/v1/me", headers={"X-API-Key": "nx_live_x_y"}).status_code == 401


def test_principal_probe_works_for_valid_session(client: TestClient) -> None:
    body = signup(client)
    resp = client.get("/v1/_probe/principal", headers=bearer(body["access_token"]))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"role": "owner"}


def test_me_returns_principal_view(client: TestClient) -> None:
    body = signup(client)
    me = client.get("/v1/me", headers=bearer(body["access_token"])).json()
    assert me["role"] == "owner"
    assert "members:manage" in me["permissions"]
    assert me["tenant"]["id"] == body["tenant"]["id"]


async def test_membership_revocation_is_immediate(
    client: TestClient, infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    owner = signup(client)
    member = await add_member_and_login(infra, owner_conn, client, owner)
    tenant = uuid.UUID(owner["tenant"]["id"])
    assert principal_ok(client, member["access_token"]) == 200
    await _owner_update(
        owner_conn,
        "UPDATE memberships SET status = 'revoked' WHERE tenant_id = $1 AND user_id = $2",
        tenant,
        uuid.UUID(member["user"]["id"]),
        tenant=tenant,
    )
    assert principal_ok(client, member["access_token"]) == 401  # the very next request
    assert client.get("/v1/me", headers=bearer(member["access_token"])).status_code == 401
    assert client.post("/v1/auth/refresh", headers=csrf_headers(client)).status_code == 401
    assert principal_ok(client, owner["access_token"]) == 200  # owner unaffected


async def test_suspended_tenant_blocks_access(
    client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    body = signup(client, email=email)
    tenant = uuid.UUID(body["tenant"]["id"])
    await _owner_update(
        owner_conn, "UPDATE tenants SET status = 'suspended' WHERE id = $1", tenant, tenant=tenant
    )
    assert principal_ok(client, body["access_token"]) == 403
    assert client.get("/v1/me", headers=bearer(body["access_token"])).status_code == 403
    assert login(client, email).status_code == 403
    assert login(client, email, tenant_slug=body["tenant"]["slug"]).status_code == 403


async def test_tenant_switching(
    client: TestClient, infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    a = signup(client, email=email)
    with app_client(infra.settings()) as other:
        b = signup(other)
    user_id, tenant_b = uuid.UUID(a["user"]["id"]), uuid.UUID(b["tenant"]["id"])
    await _owner_update(
        owner_conn,
        "INSERT INTO memberships (id, tenant_id, user_id, role_id) "
        "VALUES (gen_random_uuid(), $1, $2, '00000000-0000-7000-8000-000000000106')",
        tenant_b,
        user_id,
        tenant=tenant_b,
    )
    switched = client.post(
        "/v1/auth/switch-tenant",
        json={"tenant_id": str(tenant_b)},
        headers=bearer(a["access_token"]),
    )
    assert switched.status_code == 200, switched.text
    new = switched.json()
    assert new["tenant"]["id"] == str(tenant_b)
    assert new["tenant"]["role"] == "viewer"
    me = client.get("/v1/me", headers=bearer(new["access_token"])).json()
    assert me["tenant"]["id"] == str(tenant_b)
    assert "members:manage" not in me["permissions"]
    # Old session revoked; switching to a non-member tenant is indistinguishable from absent.
    assert client.get("/v1/me", headers=bearer(a["access_token"])).status_code == 401
    with app_client(infra.settings()) as third:
        foreign_tenant = signup(third)["tenant"]["id"]  # exists, but user is not a member
    for target in (str(uuid.uuid4()), foreign_tenant):
        miss = client.post(
            "/v1/auth/switch-tenant",
            json={"tenant_id": target},
            headers=bearer(new["access_token"]),
        )
        assert miss.status_code == 404  # identical for nonexistent and foreign tenants
    assert await audit_actions(owner_conn, tenant_b, action="auth.tenant_switched")
    assert await audit_actions(
        owner_conn, uuid.UUID(a["tenant"]["id"]), action="auth.session.revoked"
    )


async def test_switch_to_suspended_tenant_forbidden(
    client: TestClient, infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    a = signup(client)
    with app_client(infra.settings()) as other:
        b = signup(other)
    tenant_b = uuid.UUID(b["tenant"]["id"])
    await _owner_update(
        owner_conn,
        "INSERT INTO memberships (id, tenant_id, user_id, role_id) VALUES "
        "(gen_random_uuid(), $1, $2, '00000000-0000-7000-8000-000000000104')",
        tenant_b,
        uuid.UUID(a["user"]["id"]),
        tenant=tenant_b,
    )
    await _owner_update(
        owner_conn,
        "UPDATE tenants SET status = 'suspended' WHERE id = $1",
        tenant_b,
        tenant=tenant_b,
    )
    resp = client.post(
        "/v1/auth/switch-tenant",
        json={"tenant_id": str(tenant_b)},
        headers=bearer(a["access_token"]),
    )
    assert resp.status_code == 403


# =============================================================================== refresh


async def test_refresh_rotation_and_reuse_detection(
    client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    body = signup(client)
    first_refresh = client.cookies["nexus_refresh"]
    first_csrf = client.cookies["nexus_csrf"]
    r1 = client.post("/v1/auth/refresh", headers=csrf_headers(client))
    assert r1.status_code == 200, r1.text
    assert client.cookies["nexus_refresh"] != first_refresh  # rotated
    assert r1.json()["csrf_token"] != first_csrf  # CSRF token rotated too
    assert client.get("/v1/me", headers=bearer(r1.json()["access_token"])).status_code == 200
    second_refresh = client.cookies["nexus_refresh"]
    # Replay the first (already used) refresh token.
    replace_cookie(client, "nexus_refresh", first_refresh)
    replay = client.post("/v1/auth/refresh", headers=csrf_headers(client))
    assert replay.status_code == 401
    # The whole session is revoked: the newest token and the access tokens are dead.
    replace_cookie(client, "nexus_refresh", second_refresh)
    assert client.post("/v1/auth/refresh", headers=csrf_headers(client)).status_code == 401
    assert client.get("/v1/me", headers=bearer(r1.json()["access_token"])).status_code == 401
    rows = await audit_actions(
        owner_conn, uuid.UUID(body["tenant"]["id"]), action="auth.refresh.reuse_detected"
    )
    assert len(rows) == 1


@pytest.mark.filterwarnings("ignore:Setting per-request cookies:DeprecationWarning")
def test_concurrent_refresh_exactly_one_wins_and_reuse_revokes(client: TestClient) -> None:
    """Row locks serialize concurrent refreshes of one token: exactly one rotation succeeds; the
    others present an already-used token, which is reuse, so the session is revoked (strict D6)."""
    body = signup(client)
    cookies = dict(client.cookies)
    headers = csrf_headers(client)

    # One client (one event loop owning the DB/Redis pools); every racer sends the SAME refresh
    # token explicitly. Per-request cookies are deprecated in Starlette only because jar
    # persistence is ambiguous, which is exactly what we want to avoid here (filter below).
    def attempt(_: int) -> Any:
        return client.post("/v1/auth/refresh", headers=headers, cookies=cookies)

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(attempt, range(4)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 401, 401, 401], codes
    winner = next(r for r in responses if r.status_code == 200).json()
    # The session was revoked by the reuse detection: even the winner's tokens are dead.
    assert client.get("/v1/me", headers=bearer(winner["access_token"])).status_code == 401
    assert client.get("/v1/me", headers=bearer(body["access_token"])).status_code == 401


# =============================================================================== CSRF


@pytest.mark.parametrize("case", ["missing", "mismatch", "origin", "fetch_site", "foreign"])
def test_csrf_violations_rejected_without_state_change(
    client: TestClient, infra: Infra, case: str
) -> None:
    signup(client)
    good = csrf_headers(client)
    foreign = CsrfTokens(TEST_CSRF_SECRET.encode()).issue(uuid.uuid4())  # other session
    headers: dict[str, str] = {
        "missing": {},
        "mismatch": {"X-CSRF-Token": good["X-CSRF-Token"][:-2] + "AA"},
        "origin": {**good, "Origin": "https://evil.example"},
        "fetch_site": {**good, "Sec-Fetch-Site": "cross-site"},
        "foreign": {"X-CSRF-Token": foreign},
    }[case]
    if case == "foreign":
        replace_cookie(client, "nexus_csrf", foreign)
    assert client.post("/v1/auth/refresh", headers=headers).status_code == 403
    assert client.post("/v1/auth/logout", headers=headers).status_code == 403
    if case == "foreign":
        replace_cookie(client, "nexus_csrf", good["X-CSRF-Token"])
    # Nothing changed: the legitimate refresh still works.
    assert client.post("/v1/auth/refresh", headers=csrf_headers(client)).status_code == 200


def test_allowed_origin_and_same_origin_fetch_accepted(client: TestClient) -> None:
    signup(client)
    headers = csrf_headers(client, Origin="http://testserver", **{"Sec-Fetch-Site": "same-origin"})
    assert client.post("/v1/auth/refresh", headers=headers).status_code == 200


def test_csrf_secret_rotation(infra: Infra) -> None:
    new_secret = TEST_CSRF_SECRET[::-1] + "rotated-secret-material"
    with app_client(infra.settings()) as c1:
        signup(c1)
        old_csrf = c1.cookies["nexus_csrf"]
        # Rotation window: new current secret, old one validate-only.
        with app_client(
            infra.settings(csrf_secret=new_secret, csrf_previous_secrets=TEST_CSRF_SECRET)
        ) as c2:
            copy_cookies(c1, c2)
            resp = c2.post("/v1/auth/refresh", headers={"X-CSRF-Token": old_csrf})
            assert resp.status_code == 200, resp.text
            reissued = resp.json()["csrf_token"]
            codec = AccessTokenCodec.from_settings(infra.settings())
            claims = codec.decode(resp.json()["access_token"])
            # The re-issued token is signed with the NEW secret only.
            CsrfTokens(new_secret.encode()).verify(reissued, claims.session_id)
            with pytest.raises(CsrfError):
                CsrfTokens(TEST_CSRF_SECRET.encode()).verify(reissued, claims.session_id)
            # After the window closes, an old-secret token is rejected.
            with app_client(infra.settings(csrf_secret=new_secret)) as c3:
                copy_cookies(c2, c3)
                stale = CsrfTokens(TEST_CSRF_SECRET.encode()).issue(claims.session_id)
                replace_cookie(c3, "nexus_csrf", stale)
                denied = c3.post("/v1/auth/refresh", headers={"X-CSRF-Token": stale})
                assert denied.status_code == 403


# =============================================================================== logout / password


async def test_logout_revokes_session_and_clears_cookies(
    client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    body = signup(client)
    headers = csrf_headers(client)
    resp = client.post("/v1/auth/logout", headers=headers)
    assert resp.status_code == 204
    cleared = " ".join(resp.headers.get_list("set-cookie")).lower()
    assert "nexus_refresh=" in cleared
    assert "max-age=0" in cleared
    assert principal_ok(client, body["access_token"]) == 401
    assert await audit_actions(owner_conn, uuid.UUID(body["tenant"]["id"]), action="auth.logout")


async def test_password_change_revokes_other_sessions(
    infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    with app_client(infra.settings()) as s1, app_client(infra.settings()) as s2:
        body = signup(s1, email=email)
        other = login(s2, email).json()
        wrong = s1.post(
            "/v1/me/password",
            headers=bearer(body["access_token"]),
            json={"current_password": "wrong password!!", "new_password": "brand new passphrase"},
        )
        assert wrong.status_code == 401
        weak = s1.post(
            "/v1/me/password",
            headers=bearer(body["access_token"]),
            json={"current_password": PASSWORD, "new_password": "short"},
        )
        assert weak.status_code == 422
        ok = s1.post(
            "/v1/me/password",
            headers=bearer(body["access_token"]),
            json={"current_password": PASSWORD, "new_password": "brand new passphrase"},
        )
        assert ok.status_code == 204
        assert s1.get("/v1/me", headers=bearer(body["access_token"])).status_code == 200
        assert s2.get("/v1/me", headers=bearer(other["access_token"])).status_code == 401
        assert login(s1, email).status_code == 401
        assert login(s1, email, "brand new passphrase").status_code == 200
    tenant = uuid.UUID(body["tenant"]["id"])
    assert await audit_actions(owner_conn, tenant, action="auth.password_changed")
    assert await audit_actions(owner_conn, tenant, action="auth.password_change.failed")


# =============================================================================== rate limiting


def test_pair_throttle_is_progressive_and_does_not_lock_out_other_ips(infra: Infra) -> None:
    settings = infra.settings(rate_limit_login_pair_free_failures=2)
    email = unique_email()
    with app_client(settings, client_ip="198.51.100.1") as attacker:
        signup(attacker, email=email)
        assert login(attacker, email, "wrong password!!").status_code == 401
        assert login(attacker, email, "wrong password!!").status_code == 401
        throttled = login(attacker, email, PASSWORD)  # even the right password must wait
        assert throttled.status_code == 429
        assert int(throttled.headers["retry-after"]) >= 1
    with app_client(settings, client_ip="198.51.100.2") as victim:
        assert login(victim, email).status_code == 200  # no account lockout


def test_ip_rate_limit(infra: Infra) -> None:
    with app_client(infra.settings(rate_limit_login_ip_per_minute=3)) as c:
        codes = [login(c, unique_email(), PASSWORD).status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401]
    assert codes[3:] == [429, 429]


async def test_redis_unavailable_fails_closed(infra: Infra, owner_conn: asyncpg.Connection) -> None:
    dead = infra.settings(redis_url="redis://127.0.0.1:1/0")
    with app_client(dead) as c:
        resp = login(c, unique_email(), PASSWORD)
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "30"
        assert (
            c.post(
                "/v1/auth/signup",
                json={
                    "email": unique_email(),
                    "password": PASSWORD,
                    "organization_name": "O",
                    "organization_slug": unique_slug(),
                },
            ).status_code
            == 503
        )
    rows = await audit_actions(owner_conn, None, action="auth.rate_limiter_unavailable")
    assert rows


# =============================================================================== JWKS / rotation


def test_jwks_exposes_public_keys_only(client: TestClient) -> None:
    doc = client.get("/.well-known/jwks.json").json()
    assert [k["kid"] for k in doc["keys"]] == [TEST_JWT_KEYPAIR.kid]
    assert all(set(k) == {"kty", "crv", "x", "kid", "use", "alg"} for k in doc["keys"])


def test_jwt_key_rotation_end_to_end(infra: Infra) -> None:
    with app_client(infra.settings()) as c1:
        body = signup(c1)
    new_key = generate_ed25519_keypair(kid="rotated-k2")
    rotated = infra.settings(
        jwt_signing_key=new_key.private_key_b64,
        jwt_key_id=new_key.kid,
        jwt_previous_public_keys=json.dumps(
            {TEST_JWT_KEYPAIR.kid: TEST_JWT_KEYPAIR.public_key_b64}
        ),
    )
    with app_client(rotated) as c2:
        kids = [k["kid"] for k in c2.get("/.well-known/jwks.json").json()["keys"]]
        assert sorted(kids) == sorted([TEST_JWT_KEYPAIR.kid, "rotated-k2"])
        assert c2.get("/v1/me", headers=bearer(body["access_token"])).status_code == 200
    closed = infra.settings(jwt_signing_key=new_key.private_key_b64, jwt_key_id=new_key.kid)
    with app_client(closed) as c3:
        assert c3.get("/v1/me", headers=bearer(body["access_token"])).status_code == 401


# =============================================================================== authorization


async def test_require_denies_and_audits(infra: Infra, owner_conn: asyncpg.Connection) -> None:
    app = create_app(infra.settings())

    @app.get("/v1/_probe/billing", dependencies=[Depends(require("billing:read"))])
    async def probe() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app, client=("203.0.113.9", 1)) as owner_client:
        owner = signup(owner_client)
        assert (
            owner_client.get(
                "/v1/_probe/billing", headers=bearer(owner["access_token"])
            ).status_code
            == 200
        )
    with TestClient(app, client=("203.0.113.9", 1)) as c:
        owner_of_t = signup(c)
        tenant = uuid.UUID(owner_of_t["tenant"]["id"])
        viewer = await add_member_and_login(infra, owner_conn, c, owner_of_t, VIEWER_ROLE)
        resp = c.get("/v1/_probe/billing", headers=bearer(viewer["access_token"]))
        assert resp.status_code == 403
    rows = await audit_actions(owner_conn, tenant, action="authz.denied")
    assert rows
    assert "billing:read" in rows[0]["details"]


# =============================================================================== audit atomicity


async def test_audit_failure_rolls_back_login_and_signup(
    infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    with app_client(infra.settings()) as c:
        body = signup(c, email=email)
    user_id = uuid.UUID(body["user"]["id"])

    async def failing_record(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store unavailable")

    app = create_app(infra.settings())
    with TestClient(app, raise_server_exceptions=False, client=("203.0.113.7", 1)) as c:
        c.app.state.identity.audit.record = failing_record  # type: ignore[attr-defined]
        assert login(c, email).status_code == 500
        new_email, new_slug = unique_email(), unique_slug()
        resp = c.post(
            "/v1/auth/signup",
            json={
                "email": new_email,
                "password": PASSWORD,
                "organization_name": "O",
                "organization_slug": new_slug,
            },
        )
        assert resp.status_code == 500
    # Login: no session was created beyond the signup one.
    async with owner_conn.transaction():
        await owner_conn.execute(
            "SELECT set_config('app.tenant_id', $1, true)", body["tenant"]["id"]
        )
        sessions = await owner_conn.fetchval(
            "SELECT count(*) FROM auth_sessions WHERE user_id = $1", user_id
        )
    assert sessions == 1
    # Signup: the account was never created, so the email is still free.
    with app_client(infra.settings()) as c:
        signup(c, email=new_email, slug=new_slug)


# =============================================================================== log hygiene


def test_no_secrets_in_application_logs(infra: Infra, capsys: pytest.CaptureFixture[str]) -> None:
    email = unique_email()
    with app_client(infra.settings(log_format="json")) as c:
        body = signup(c, email=email)
        refresh_value = c.cookies["nexus_refresh"]
        csrf_value = c.cookies["nexus_csrf"]
        login(c, email, "wrong password!!")
        refreshed = c.post("/v1/auth/refresh", headers=csrf_headers(c)).json()
        c.get("/v1/me", headers=bearer(body["access_token"]))
        c.get(f"/v1/me?access_token={body['access_token']}")
    out = capsys.readouterr().out
    assert "http_request" in out  # logging is active
    for secret in (
        PASSWORD,
        "wrong password!!",
        body["access_token"],
        refreshed["access_token"],
        refresh_value,
        csrf_value,
        refreshed["csrf_token"],
        TEST_CSRF_SECRET,
        TEST_JWT_KEYPAIR.private_key_b64,
        "$argon2id$",
    ):
        assert secret not in out, f"leaked: {secret[:12]}..."
