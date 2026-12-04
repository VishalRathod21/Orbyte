"""Operator password reset (U1, ADR-0017): ``nexus users reset-password``.

The reset itself runs against real PostgreSQL as ``nexus_app``. The CLI tests drive
``nexus.cli.main`` with a patched terminal (prompt, tty) and the real database.
"""

from __future__ import annotations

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
from nexus.core.security.passwords import PasswordService
from nexus.core.tenancy import TenantDatabase
from nexus.modules.audit.service import AuditService
from nexus.modules.identity.operator import (
    OperatorResetError,
    operator_actor_id,
    reset_password_by_operator,
)
from tests.integration.auth_support import PASSWORD, Infra, audit_actions, bearer, login
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.mgmt_support import Org, new_org, org_client

NEW_PASSWORD = "a brand new operator-set passphrase"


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
    with org_client(infra, ip="203.0.113.70") as c:
        yield c


@pytest.fixture
def two_orgs(client: TestClient, infra: Infra) -> Iterator[tuple[Org, Org, dict[str, Any]]]:
    """A user who owns org A and is a member of org B, with live sessions in both."""
    a = new_org(client, with_roles=("owner",))
    with org_client(infra, ip="203.0.113.71") as other:
        b = new_org(other, with_roles=("owner",))
        invite = b.invite("owner", a["owner"].email, "member").json()
        joined = b.accept(invite["token"])
        assert joined.status_code == 200, joined.text
        user = {
            "email": a["owner"].email,
            "user_id": a["owner"].user_id,
            "tokens": [a["owner"].token, joined.json()["access_token"]],
        }
        yield a, b, user


async def _reset(db: TenantDatabase, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "db": db,
        "audit": AuditService(db),
        "passwords": PasswordService(),
        "new_password": NEW_PASSWORD,
        "operator_login": "alice-ops",
        **overrides,
    }
    return await reset_password_by_operator(**kwargs)


def _alive(client: TestClient, tokens: list[str]) -> list[int]:
    return [client.get("/v1/me", headers=bearer(t)).status_code for t in tokens]


async def test_reset_changes_password_revokes_every_session_and_audits(
    app_db: TenantDatabase,
    client: TestClient,
    owner_conn: asyncpg.Connection,
    two_orgs: tuple[Org, Org, dict[str, Any]],
) -> None:
    a, b, user = two_orgs
    assert _alive(client, user["tokens"]) == [200, 200]
    result = await _reset(app_db, email=user["email"].upper(), tenant=b.slug)
    assert result.user_id == user["user_id"]
    assert result.tenant_id == b.tenant_id
    assert result.sessions_revoked == 2
    assert _alive(client, user["tokens"]) == [401, 401]  # every tenant, immediately
    assert login(client, user["email"]).status_code == 401  # old password gone
    assert login(client, user["email"], NEW_PASSWORD).status_code == 200
    rows = await audit_actions(owner_conn, b.tenant_id, action="auth.password_reset_by_operator")
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "operator"
    assert rows[0]["actor_id"] == operator_actor_id("alice-ops")
    details = json.loads(rows[0]["details"])
    assert details == {"operator": "alice-ops", "sessions_revoked": 2}
    assert NEW_PASSWORD not in rows[0]["details"]
    # The tenant may also be named by id.
    again = await _reset(app_db, email=user["email"], tenant=str(a.tenant_id),
                         new_password=PASSWORD)  # fmt: skip
    assert again.tenant_id == a.tenant_id


async def test_refusals_change_nothing(
    app_db: TenantDatabase,
    client: TestClient,
    infra: Infra,
    two_orgs: tuple[Org, Org, dict[str, Any]],
) -> None:
    a, b, user = two_orgs
    with org_client(infra, ip="203.0.113.72") as c:
        stranger_org = new_org(c, with_roles=("owner",))
    cases: list[dict[str, Any]] = [
        {"email": "nobody@example.com", "tenant": a.slug},  # no such user
        {"email": "not-an-email", "tenant": a.slug},
        {"email": user["email"], "tenant": stranger_org.slug},  # not a member there
        {"email": user["email"], "tenant": "no-such-org"},
        {"email": user["email"], "tenant": str(uuid.uuid4())},
        {"email": user["email"], "tenant": a.slug, "new_password": "short"},  # policy
    ]
    for case in cases:
        with pytest.raises(OperatorResetError):
            await _reset(app_db, **case)
    # Removed from B: B can no longer be named.
    membership = b.membership_id(user["user_id"])
    assert b.delete(f"/v1/members/{membership}", "owner").status_code == 204
    with pytest.raises(OperatorResetError):
        await _reset(app_db, email=user["email"], tenant=b.slug)
    assert _alive(client, user["tokens"][:1]) == [200]  # A session untouched
    assert login(client, user["email"]).status_code == 200  # password untouched


async def test_audit_failure_rolls_everything_back(
    app_db: TenantDatabase,
    client: TestClient,
    owner_conn: asyncpg.Connection,
    two_orgs: tuple[Org, Org, dict[str, Any]],
) -> None:
    a, _, user = two_orgs

    class FailingAudit(AuditService):
        async def record(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("audit store down")

    with pytest.raises(RuntimeError):
        await _reset(app_db, audit=FailingAudit(app_db), email=user["email"], tenant=a.slug)
    assert _alive(client, user["tokens"]) == [200, 200]
    assert login(client, user["email"]).status_code == 200
    assert login(client, user["email"], NEW_PASSWORD).status_code == 401
    assert not await audit_actions(owner_conn, a.tenant_id,
                                   action="auth.password_reset_by_operator")  # fmt: skip


# ================================================================== CLI


def _cli(argv: list[str], *, tty: bool, answers: list[str], settings: Any = None) -> None:
    with (
        mock.patch.object(sys.stdin, "isatty", return_value=tty),
        mock.patch("getpass.getpass", side_effect=answers),
        mock.patch("getpass.getuser", return_value="bob-ops"),
        mock.patch("nexus.core.config.get_settings", return_value=settings),
    ):
        cli.main(argv)


def test_cli_never_takes_the_password_as_an_argument() -> None:
    for argv in (
        ["users", "reset-password", "--email", "a@example.com", "--tenant", "x", "--password",
         "hunter2hunter2"],
        ["users", "reset-password", "--email", "a@example.com", "--tenant", "x", "hunter2"],
        ["users", "reset-password", "--email", "a@example.com"],  # tenant is required
        ["users", "reset-password", "--tenant", "x"],  # email is required
        ["users"],
    ):  # fmt: skip
        with pytest.raises(SystemExit) as info:
            _cli(argv, tty=True, answers=[])
        assert info.value.code == 2, argv


def test_cli_refuses_without_a_terminal_or_on_mismatch() -> None:
    argv = ["users", "reset-password", "--email", "a@example.com", "--tenant", "x"]
    with pytest.raises(SystemExit, match="interactive terminal is required"):
        _cli(argv, tty=False, answers=[NEW_PASSWORD, NEW_PASSWORD])
    with pytest.raises(SystemExit, match="do not match"):
        _cli(argv, tty=True, answers=[NEW_PASSWORD, NEW_PASSWORD + "x"])


def test_cli_end_to_end(
    infra: Infra,
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
    two_orgs: tuple[Org, Org, dict[str, Any]],
) -> None:
    a, _, user = two_orgs
    argv = ["users", "reset-password", "--email", user["email"], "--tenant", a.slug]
    _cli(argv, tty=True, answers=[NEW_PASSWORD, NEW_PASSWORD], settings=infra.settings())
    out = capsys.readouterr().out
    assert "2 session(s) revoked" in out
    assert NEW_PASSWORD not in out
    assert login(client, user["email"], NEW_PASSWORD).status_code == 200
    assert _alive(client, user["tokens"]) == [401, 401]
    # Refusals and failures exit non-zero with a safe message.
    with pytest.raises(SystemExit, match="refused: No such user"):
        _cli(["users", "reset-password", "--email", "ghost@example.com", "--tenant", a.slug],
             tty=True, answers=[NEW_PASSWORD, NEW_PASSWORD], settings=infra.settings())  # fmt: skip
    with (
        mock.patch.object(AuditService, "record", side_effect=RuntimeError("down")),
        pytest.raises(SystemExit, match="nothing was changed"),
    ):
        _cli(argv, tty=True, answers=[PASSWORD, PASSWORD], settings=infra.settings())
    assert login(client, user["email"], NEW_PASSWORD).status_code == 200  # unchanged


# ================================================================== cross-tenant scope (review)


async def _session_states(
    owner_conn: asyncpg.Connection, tenant_id: uuid.UUID
) -> dict[uuid.UUID, list[bool]]:
    """user_id -> [revoked?] for every session in the tenant (read as the migration role)."""
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant_id))
        rows = await owner_conn.fetch(
            "SELECT user_id, revoked_at IS NOT NULL AS revoked FROM auth_sessions "
            "WHERE tenant_id = $1",
            tenant_id,
        )
    states: dict[uuid.UUID, list[bool]] = {}
    for row in rows:
        states.setdefault(row["user_id"], []).append(row["revoked"])
    return states


async def test_cross_tenant_revocation_is_exactly_the_users_own_sessions(
    app_db: TenantDatabase,
    client: TestClient,
    owner_conn: asyncpg.Connection,
    two_orgs: tuple[Org, Org, dict[str, Any]],
) -> None:
    """U is in A and B. V (B's owner) also joins A; W is only in A. Resetting U, named via A,
    revokes all of U's sessions in A *and* B and nothing else, through RLS's self-scope."""
    a, b, user = two_orgs
    u_id = user["user_id"]
    v = b["owner"]
    v_in_a = a.invite("owner", v.email, "viewer").json()
    v_token_a = a.accept(v_in_a["token"]).json()["access_token"]
    w = a.join("member", label="w")
    others = [v.token, v_token_a, w.token]
    assert _alive(client, user["tokens"] + others) == [200] * 5

    result = await _reset(app_db, email=user["email"], tenant=a.slug)

    assert result.sessions_revoked == 2
    for tenant in (a.tenant_id, b.tenant_id):
        states = await _session_states(owner_conn, tenant)
        assert all(states[u_id]), tenant  # every one of U's sessions, in both tenants
        for other_user, revoked in states.items():
            if other_user != u_id:
                assert not any(revoked), (tenant, other_user)  # everyone else untouched
    assert _alive(client, user["tokens"]) == [401, 401]
    assert _alive(client, others) == [200, 200, 200]
    # Audit: one row, in the named tenant, attributed to the operator (never to the user).
    named = await audit_actions(owner_conn, a.tenant_id, action="auth.password_reset_by_operator")
    assert len(named) == 1
    assert named[0]["actor_type"] == "operator"
    assert named[0]["actor_id"] != u_id
    assert not await audit_actions(
        owner_conn, b.tenant_id, action="auth.password_reset_by_operator"
    )


async def test_the_self_scope_grants_nothing_beyond_the_users_own_rows(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org, dict[str, Any]]
) -> None:
    """The exact context the reset writes in, TenantContext(A, U), probed for any wider reach."""
    from sqlalchemy import text

    from nexus.core.tenancy import TenantContext

    a, b, user = two_orgs
    v = b["owner"]
    ctx = TenantContext(tenant_id=a.tenant_id, user_id=user["user_id"])
    async with app_db.scoped(ctx) as s:
        other_pw = await s.execute(
            text("UPDATE users SET password_hash = password_hash WHERE id = :v"), {"v": v.user_id}
        )
        other_sessions = await s.execute(
            text(
                "UPDATE auth_sessions SET revoked_at = now(), revoked_reason = 'probe' "
                "WHERE user_id = :v"
            ),
            {"v": v.user_id},
        )
        b_rows = await s.execute(
            text("SELECT user_id FROM auth_sessions WHERE tenant_id = :b"), {"b": b.tenant_id}
        )
        b_members = await s.execute(
            text("SELECT user_id FROM memberships WHERE tenant_id = :b"), {"b": b.tenant_id}
        )
        b_audit = await s.execute(
            text("SELECT count(*) FROM audit_log WHERE tenant_id = :b"), {"b": b.tenant_id}
        )
        b_seen = {row[0] for row in b_rows}
        b_member_seen = {row[0] for row in b_members}
        b_audit_count = b_audit.scalar()
        await s.rollback()
    assert other_pw.rowcount == 0  # type: ignore[attr-defined]  # another user's password
    assert other_sessions.rowcount == 0  # type: ignore[attr-defined]  # another user's sessions
    assert b_seen == {user["user_id"]}  # in B, only U's OWN sessions are visible
    assert b_member_seen == {user["user_id"]}  # and only U's own membership
    assert b_audit_count == 0  # B's audit log stays invisible


async def test_no_unscoped_session_is_available_to_the_cli(infra: Infra) -> None:
    """The CLI's database handle is the same guarded gateway as the API: raw access raises."""
    from sqlalchemy import text

    from nexus.core.container import database_only
    from nexus.core.tenancy import UnscopedDatabaseAccessError

    async with database_only(infra.settings()) as db:
        with pytest.raises(UnscopedDatabaseAccessError):
            async with db.engine.connect() as conn:
                await conn.execute(text("SELECT count(*) FROM users"))


async def test_failure_after_the_password_write_rolls_everything_back(
    app_db: TenantDatabase,
    client: TestClient,
    two_orgs: tuple[Org, Org, dict[str, Any]],
) -> None:
    a, _, user = two_orgs
    with (
        mock.patch(
            "nexus.modules.identity.operator.mrepo.revoke_all_user_sessions",
            side_effect=RuntimeError("revocation failed"),
        ),
        pytest.raises(RuntimeError),
    ):
        await _reset(app_db, email=user["email"], tenant=a.slug)
    assert login(client, user["email"]).status_code == 200  # hash write rolled back
    assert login(client, user["email"], NEW_PASSWORD).status_code == 401
    assert _alive(client, user["tokens"]) == [200, 200]
