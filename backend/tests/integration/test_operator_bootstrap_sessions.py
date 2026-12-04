"""Step 8 operator CLI: ``bootstrap-tenant``, ``sessions revoke-all``, ``keys generate-jwt``.

Real PostgreSQL as ``nexus_app`` (RLS, migrations 0001-0010). Sessions are created through the real
HTTP login flow so that "untouched" is checked against live tokens, not just rows.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Iterator
from typing import Any
from unittest import mock

import asyncpg
import pytest
from fastapi.testclient import TestClient

from nexus import cli
from nexus.core.security.keys import load_ed25519_private_key, load_ed25519_public_key
from nexus.core.security.passwords import PasswordService
from nexus.core.tenancy import TenantDatabase
from nexus.modules.audit.service import AuditService
from nexus.modules.identity.operator import (
    OperatorResetError,
    bootstrap_tenant,
    operator_actor_id,
    revoke_sessions_by_operator,
)
from tests.integration.auth_support import PASSWORD, Infra, bearer, login, signup, unique_email
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.helpers import OWNER, run, tctx
from tests.integration.mgmt_support import Org, new_org, org_client

OWNER_PASSWORD = "the founding owner's passphrase"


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
    with org_client(infra, ip="203.0.113.80") as c:
        yield c


def _never() -> str:
    raise AssertionError("the password must not be prompted for")


async def _boot(db: TenantDatabase, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "db": db,
        "audit": AuditService(db),
        "passwords": PasswordService(),
        "slug": f"boot-{uuid.uuid4().hex[:8]}",
        "name": "Booted Org",
        "owner_email": unique_email("founder"),
        "owner_name": "Founder",
        "password_provider": lambda: OWNER_PASSWORD,
        "operator_login": "ops-alice",
        **overrides,
    }
    return await bootstrap_tenant(**kwargs)


async def _tenant_rows(owner_conn: asyncpg.Connection, tenant: uuid.UUID) -> dict[str, Any]:
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant))
        return {
            "memberships": await owner_conn.fetch(
                "SELECT user_id, role_id, status FROM memberships WHERE tenant_id = $1", tenant
            ),
            "audit": await owner_conn.fetch(
                "SELECT action, actor_type, actor_id, details::text AS details FROM audit_log "
                "WHERE tenant_id = $1 ORDER BY created_at",
                tenant,
            ),
        }


async def _slug_exists(owner_conn: asyncpg.Connection, slug: str) -> bool:
    async with owner_conn.transaction():
        await owner_conn.execute("ALTER TABLE tenants NO FORCE ROW LEVEL SECURITY")
        found = await owner_conn.fetchval("SELECT count(*) FROM tenants WHERE slug = $1", slug)
        await owner_conn.execute("ALTER TABLE tenants FORCE ROW LEVEL SECURITY")
    return bool(found)


# ================================================================== bootstrap-tenant


async def test_bootstrap_creates_exactly_one_founding_owner_and_audits(
    app_db: TenantDatabase, client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email("founder")
    result = await _boot(app_db, owner_email=email.upper())
    assert result.created
    assert result.new_user
    rows = await _tenant_rows(owner_conn, result.tenant_id)
    assert [(m["user_id"], m["role_id"], m["status"]) for m in rows["memberships"]] == [
        (result.owner_user_id, OWNER, "active")
    ]
    assert [r["action"] for r in rows["audit"]] == ["tenant.bootstrapped"]
    audit = rows["audit"][0]
    assert audit["actor_type"] == "operator"
    assert audit["actor_id"] == operator_actor_id("ops-alice")
    assert json.loads(audit["details"]) == {
        "operator": "ops-alice", "slug": result.slug,
        "owner_user_id": str(result.owner_user_id), "new_user": True,
    }  # fmt: skip
    assert OWNER_PASSWORD not in audit["details"]
    resp = login(client, email, OWNER_PASSWORD, tenant_slug=result.slug)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tenant"]["role"] == "owner"


async def test_rerun_is_safe_and_changes_nothing(
    app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email("rerun")
    first = await _boot(app_db, owner_email=email)
    again = await _boot(app_db, slug=first.slug, owner_email=email, password_provider=_never)
    assert not again.created
    assert again.tenant_id == first.tenant_id
    assert again.owner_user_id == first.owner_user_id
    rows = await _tenant_rows(owner_conn, first.tenant_id)
    assert len(rows["memberships"]) == 1
    assert len(rows["audit"]) == 1  # the rerun wrote nothing


async def test_existing_account_becomes_founding_owner_without_a_password_prompt(
    app_db: TenantDatabase, client: TestClient
) -> None:
    existing = signup(client)
    email = existing["user"]["email"]
    result = await _boot(app_db, owner_email=email, password_provider=_never)
    assert result.created
    assert not result.new_user
    assert str(result.owner_user_id) == existing["user"]["id"]
    resp = login(client, email, PASSWORD, tenant_slug=result.slug)  # original password intact
    assert resp.status_code == 200
    assert {t["slug"] for t in resp.json()["tenants"]} >= {result.slug, existing["tenant"]["slug"]}


async def test_bootstrap_refusals_leave_no_partial_state(
    app_db: TenantDatabase, client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    taken = await _boot(app_db)
    email = unique_email("loser")
    with pytest.raises(OperatorResetError, match="already in use"):
        await _boot(app_db, slug=taken.slug, owner_email=email)
    assert login(client, email, OWNER_PASSWORD).status_code == 401  # user creation rolled back
    for overrides in (
        {"slug": "admin"},  # reserved
        {"slug": "Bad_Slug"},
        {"slug": "x"},
        {"name": "   "},
        {"name": "n" * 201},
        {"owner_email": "not-an-email"},
        {"owner_name": "o" * 201},
        {"password_provider": lambda: "short"},  # password policy
    ):
        with pytest.raises(OperatorResetError):
            await _boot(app_db, **overrides)
    assert not await _slug_exists(owner_conn, "admin")


async def test_disabled_owner_account_is_refused(
    app_db: TenantDatabase, client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    existing = signup(client)
    user_id = uuid.UUID(existing["user"]["id"])
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.user_id', $1, true)", str(user_id))
        await owner_conn.execute("UPDATE users SET status = 'disabled' WHERE id = $1", user_id)
    with pytest.raises(OperatorResetError, match="disabled"):
        await _boot(app_db, owner_email=existing["user"]["email"], password_provider=_never)


async def test_concurrent_bootstraps_of_one_slug_create_one_tenant(
    app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    slug = f"race-{uuid.uuid4().hex[:8]}"
    outcomes = await asyncio.gather(
        _boot(app_db, slug=slug), _boot(app_db, slug=slug), return_exceptions=True
    )
    created = [o for o in outcomes if not isinstance(o, BaseException)]
    refused = [o for o in outcomes if isinstance(o, OperatorResetError)]
    assert len(created) == 1, outcomes
    assert len(refused) == 1, outcomes
    rows = await _tenant_rows(owner_conn, created[0].tenant_id)
    assert len(rows["memberships"]) == 1


async def test_a_bootstrapped_tenant_cannot_gain_a_second_self_made_owner(
    app_db: TenantDatabase, client: TestClient
) -> None:
    """Exactly one founding owner: once the tenant has a member, the founding path is closed."""
    result = await _boot(app_db)
    stranger = uuid.UUID(signup(client)["user"]["id"])
    with pytest.raises(Exception, match="requires an accepted invitation"):
        await run(app_db, tctx(result.tenant_id, stranger),
                  "INSERT INTO memberships (id, tenant_id, user_id, role_id) "
                  "VALUES (gen_random_uuid(), :t, :u, :r)",
                  t=result.tenant_id, u=stranger, r=OWNER)  # fmt: skip


async def test_bootstrap_audit_failure_rolls_everything_back(
    app_db: TenantDatabase, client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    class FailingAudit(AuditService):
        async def record(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("audit store down")

    slug, email = f"fail-{uuid.uuid4().hex[:8]}", unique_email("failing")
    with pytest.raises(RuntimeError):
        await _boot(app_db, audit=FailingAudit(app_db), slug=slug, owner_email=email)
    assert not await _slug_exists(owner_conn, slug)
    assert login(client, email, OWNER_PASSWORD).status_code == 401


# ================================================================== sessions revoke-all


@pytest.fixture
def world(client: TestClient, infra: Infra) -> Iterator[dict[str, Any]]:
    """Tenant A: U1 (owner) and U2. Tenant B: U3 (owner) and U1. Live sessions everywhere."""
    a = new_org(client, with_roles=("owner", "member"))
    with org_client(infra, ip="203.0.113.81") as other:
        b = new_org(other, with_roles=("owner",))
        joined = b.accept(b.invite("owner", a["owner"].email, "viewer").json()["token"])
        assert joined.status_code == 200
        yield {
            "a": a,
            "b": b,
            "u1_a": a["owner"].token,
            "u2_a": a["member"].token,
            "u3_b": b["owner"].token,
            "u1_b": joined.json()["access_token"],
        }


def _alive(client: TestClient, world: dict[str, Any]) -> dict[str, int]:
    return {
        k: client.get("/v1/me", headers=bearer(world[k])).status_code
        for k in ("u1_a", "u2_a", "u3_b", "u1_b")
    }


async def _revoke(db: TenantDatabase, tenant: uuid.UUID, email: str | None, **kw: Any) -> Any:
    return await revoke_sessions_by_operator(
        db=db, audit=kw.get("audit", AuditService(db)), tenant_id=tenant, email=email,
        operator_login="ops-bob",
    )  # fmt: skip


async def _revocation_audit(owner_conn: asyncpg.Connection, tenant: uuid.UUID) -> list[Any]:
    rows = (await _tenant_rows(owner_conn, tenant))["audit"]
    return [r for r in rows if r["action"] == "auth.sessions_revoked_by_operator"]


async def test_tenant_wide_revocation_touches_only_that_tenant(
    app_db: TenantDatabase, client: TestClient, owner_conn: asyncpg.Connection,
    world: dict[str, Any],
) -> None:  # fmt: skip
    a: Org = world["a"]
    b: Org = world["b"]
    assert set(_alive(client, world).values()) == {200}
    result = await _revoke(app_db, a.tenant_id, None)
    assert result.sessions_revoked == 2
    assert result.user_id is None
    # A's sessions are gone; B's, including U1's own session in B, are untouched.
    assert _alive(client, world) == {"u1_a": 401, "u2_a": 401, "u3_b": 200, "u1_b": 200}
    rows = await _revocation_audit(owner_conn, a.tenant_id)
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "operator"
    assert json.loads(rows[0]["details"]) == {
        "operator": "ops-bob", "scope": "tenant", "sessions_revoked": 2,
    }  # fmt: skip
    assert not await _revocation_audit(owner_conn, b.tenant_id)
    # Final and repeatable: a rerun revokes nothing more (and is still audited).
    assert (await _revoke(app_db, a.tenant_id, None)).sessions_revoked == 0
    assert len(await _revocation_audit(owner_conn, a.tenant_id)) == 2


async def test_member_scoped_revocation_touches_only_that_member_in_that_tenant(
    app_db: TenantDatabase, client: TestClient, owner_conn: asyncpg.Connection,
    world: dict[str, Any],
) -> None:  # fmt: skip
    a: Org = world["a"]
    result = await _revoke(app_db, a.tenant_id, a["owner"].email.upper())
    assert result.sessions_revoked == 1
    assert result.user_id == a["owner"].user_id
    assert _alive(client, world) == {"u1_a": 401, "u2_a": 200, "u3_b": 200, "u1_b": 200}
    details = json.loads((await _revocation_audit(owner_conn, a.tenant_id))[0]["details"])
    assert details["scope"] == "user"
    assert details["user_id"] == str(a["owner"].user_id)


async def test_revocation_refusals_change_nothing(
    app_db: TenantDatabase, client: TestClient, world: dict[str, Any]
) -> None:
    a: Org = world["a"]
    b: Org = world["b"]
    for tenant, email in (
        (uuid.uuid4(), None),  # no such tenant
        (uuid.UUID(int=0), None),
        (a.tenant_id, "nobody@example.com"),  # no such user
        (a.tenant_id, "not-an-email"),
        (a.tenant_id, b["owner"].email),  # a real user, but not a member of A
    ):
        with pytest.raises(OperatorResetError):
            await _revoke(app_db, tenant, email)
    assert set(_alive(client, world).values()) == {200}


async def test_revocation_audit_failure_rolls_back(
    app_db: TenantDatabase, client: TestClient, world: dict[str, Any]
) -> None:
    class FailingAudit(AuditService):
        async def record(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("audit store down")

    with pytest.raises(RuntimeError):
        await _revoke(app_db, world["a"].tenant_id, None, audit=FailingAudit(app_db))
    assert set(_alive(client, world).values()) == {200}


# ================================================================== CLI


def _cli(argv: list[str], *, settings: Any = None, answers: list[str] | None = None) -> None:
    with (
        mock.patch.object(sys.stdin, "isatty", return_value=True),
        mock.patch("getpass.getpass", side_effect=answers or []),
        mock.patch("getpass.getuser", return_value="ops-cli"),
        mock.patch("nexus.core.config.get_settings", return_value=settings),
    ):
        cli.main(argv)


def test_cli_bootstrap_and_revoke_end_to_end(
    infra: Infra, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    slug, email = f"cli-{uuid.uuid4().hex[:8]}", unique_email("cli")
    argv = ["bootstrap-tenant", "--slug", slug, "--name", "CLI Org", "--owner-email", email]
    _cli(argv, settings=infra.settings(), answers=[OWNER_PASSWORD, OWNER_PASSWORD])
    out = capsys.readouterr().out
    assert OWNER_PASSWORD not in out
    line = next(ln for ln in out.splitlines() if ln.startswith("Created organization"))
    assert line.startswith(f"Created organization {slug} (")
    tenant_id = line.split("(")[1].split(")")[0]
    _cli(argv, settings=infra.settings())  # rerun: no prompt, nothing changed
    assert "Already bootstrapped (nothing changed)" in capsys.readouterr().out
    token = login(client, email, OWNER_PASSWORD).json()["access_token"]
    with pytest.raises(SystemExit, match="needs --yes"):
        _cli(["sessions", "revoke-all", "--tenant", tenant_id], settings=infra.settings())
    _cli(["sessions", "revoke-all", "--tenant", tenant_id, "--email", email],
         settings=infra.settings())  # fmt: skip
    assert "Revoked 1 session(s) for user" in capsys.readouterr().out
    assert client.get("/v1/me", headers=bearer(token)).status_code == 401
    _cli(["sessions", "revoke-all", "--tenant", tenant_id, "--yes"], settings=infra.settings())
    assert "Revoked 0 session(s) for all members" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="refused: No such organization"):
        _cli(["sessions", "revoke-all", "--tenant", str(uuid.uuid4()), "--yes"],
             settings=infra.settings())  # fmt: skip


def test_cli_arguments_never_carry_secrets_and_are_validated() -> None:
    for argv in (
        ["bootstrap-tenant", "--slug", "s", "--name", "n", "--owner-email", "e@x.io",
         "--password", "hunter2hunter2"],
        ["bootstrap-tenant", "--slug", "s", "--name", "n"],  # owner email required
        ["sessions", "revoke-all"],  # tenant required
        ["sessions", "revoke-all", "--tenant", "not-a-uuid", "--yes"],
        ["keys", "generate-jwt", "--private-key", "x"],
    ):  # fmt: skip
        with pytest.raises(SystemExit) as info:
            _cli(argv)
        assert info.value.code == 2, argv


def test_cli_bootstrap_of_a_new_owner_needs_a_terminal(infra: Infra) -> None:
    argv = ["bootstrap-tenant", "--slug", f"tty-{uuid.uuid4().hex[:8]}", "--name", "N",
            "--owner-email", unique_email("tty")]  # fmt: skip
    with (
        mock.patch.object(sys.stdin, "isatty", return_value=False),
        mock.patch("nexus.core.config.get_settings", return_value=infra.settings()),
        pytest.raises(SystemExit, match="interactive terminal is required"),
    ):
        cli.main(argv)


def test_keys_generate_jwt_prints_a_usable_pair(capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["keys", "generate-jwt", "--kid", "rotation-2026"])
    captured = capsys.readouterr()
    lines = dict(
        line.split("=", 1) for line in captured.out.splitlines() if line.startswith("NEXUS_")
    )
    assert lines["NEXUS_JWT_KEY_ID"] == "rotation-2026"
    private = load_ed25519_private_key(lines["NEXUS_JWT_SIGNING_KEY"])
    public_b64 = captured.out.split("NEXUS_JWT_PREVIOUS_PUBLIC_KEYS: ")[1].strip()
    assert load_ed25519_public_key(public_b64).public_bytes_raw() == (
        private.public_key().public_bytes_raw()
    )
    assert "Never commit" in captured.err
    with pytest.raises(SystemExit, match="refused"):
        cli.main(["keys", "generate-jwt", "--kid", "bad kid!"])
