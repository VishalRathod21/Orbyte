"""Session revocation is final (migration 0008, ADR-0016): real PostgreSQL, restricted role.

Runtime writes go through ``TenantDatabase`` as ``nexus_app`` (the exact production gateway).
The HTTP flows (refresh reuse, logout, password change) run through the real app.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import asyncpg
import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext, TenantDatabase
from nexus.modules.identity import repository as repo
from tests.integration.auth_support import (
    PASSWORD,
    Infra,
    app_client,
    bearer,
    csrf_headers,
    login,
    replace_cookie,
    signup,
    unique_email,
)
from tests.integration.conftest import (
    PostgresInfo,
    S3Info,
    alembic_config,
    allow_retention_downgrade,
)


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
    with app_client(infra.settings()) as c:
        yield c


class Session:
    """A signed-up user's live session, as the database knows it."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.token: str = body["access_token"]
        self.tenant_id = uuid.UUID(body["tenant"]["id"])
        self.user_id = uuid.UUID(body["user"]["id"])
        claims = jwt.decode(self.token, options={"verify_signature": False})
        self.id = uuid.UUID(claims["sid"])

    def user_ctx(self) -> TenantContext:
        return TenantContext(tenant_id=self.tenant_id, user_id=self.user_id)

    def system_ctx(self) -> TenantContext:
        return TenantContext(
            tenant_id=self.tenant_id,
            actor_type=ActorType.SYSTEM,
            purpose=SystemPurpose.AUTH_REFRESH,
        )


def _authenticates(client: TestClient, session: Session) -> bool:
    status: int = client.get("/v1/me", headers=bearer(session.token)).status_code
    assert status in {200, 401}, status
    return status == 200


async def _row(owner_conn: asyncpg.Connection, session: Session) -> dict[str, Any]:
    async with owner_conn.transaction():
        await owner_conn.execute(
            "SELECT set_config('app.tenant_id', $1, true)", str(session.tenant_id)
        )
        row = await owner_conn.fetchrow(
            "SELECT revoked_at, revoked_reason, last_used_at FROM auth_sessions WHERE id = $1",
            session.id,
        )
    assert row is not None
    return dict(row)


async def _sql(db: TenantDatabase, ctx: TenantContext, sql: str, **params: Any) -> int:
    async with db.scoped(ctx) as s:
        result = await s.execute(text(sql), params)
        return int(result.rowcount)  # type: ignore[attr-defined]


async def _revoke(db: TenantDatabase, session: Session, reason: str = "logout") -> bool:
    async with db.scoped(session.user_ctx()) as s:
        return await repo.revoke_session(s, session.id, reason)


class _RollBack(Exception):  # noqa: N818 - control flow, not an error
    """Raised inside a scope to roll its transaction back."""


async def _owner_reactivate(owner_conn: asyncpg.Connection, session: Session) -> None:
    async with owner_conn.transaction():
        await owner_conn.execute(
            "SELECT set_config('app.tenant_id', $1, true)", str(session.tenant_id)
        )
        await owner_conn.execute(
            "UPDATE auth_sessions SET revoked_at = NULL, revoked_reason = NULL WHERE id = $1",
            session.id,
        )


async def _rowcount_then_roll_back(db: TenantDatabase, session: Session, sql: str) -> int:
    count = -1
    try:
        async with db.scoped(session.user_ctx()) as s:
            count = int((await s.execute(text(sql), {"id": session.id})).rowcount)  # type: ignore[attr-defined]
            raise _RollBack
    except _RollBack:
        pass
    return count


REACTIVATIONS = [
    "UPDATE auth_sessions SET revoked_at = NULL, revoked_reason = NULL WHERE id = :id",
    "UPDATE auth_sessions SET revoked_at = NULL WHERE id = :id",
    "UPDATE auth_sessions SET revoked_reason = NULL WHERE id = :id",
    "UPDATE auth_sessions SET revoked_at = NULL, revoked_reason = NULL, last_used_at = now() "
    "WHERE id = :id",
]


# ================================================================== the database rule


async def test_active_session_can_be_revoked_and_fails_auth_immediately(
    client: TestClient, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    session = Session(signup(client))
    assert _authenticates(client, session)
    assert await _revoke(app_db, session, "logout") is True
    row = await _row(owner_conn, session)
    assert row["revoked_at"] is not None
    assert row["revoked_reason"] == "logout"
    assert not _authenticates(client, session)  # the very next request


@pytest.mark.parametrize("sql", REACTIVATIONS)
@pytest.mark.parametrize("context", ["user", "system"])
async def test_runtime_role_cannot_reactivate_a_revoked_session(
    client: TestClient,
    app_db: TenantDatabase,
    owner_conn: asyncpg.Connection,
    sql: str,
    context: str,
) -> None:
    session = Session(signup(client))
    await _revoke(app_db, session)
    before = await _row(owner_conn, session)
    ctx = session.user_ctx() if context == "user" else session.system_ctx()
    with pytest.raises(DBAPIError, match="session revocation is final") as info:
        await _sql(app_db, ctx, sql, id=session.id)
    assert getattr(info.value.orig, "sqlstate", None) == "42501"
    assert await _row(owner_conn, session) == before
    assert not _authenticates(client, session)


async def test_migration_role_is_bound_by_the_invariant_too(
    client: TestClient, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    session = Session(signup(client))
    await _revoke(app_db, session)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="session revocation is final"):
        await _owner_reactivate(owner_conn, session)
    assert not _authenticates(client, session)


async def test_repeated_revocation_is_safe_and_keeps_the_original_record(
    client: TestClient, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    session = Session(signup(client))
    await _revoke(app_db, session, "logout")
    original = await _row(owner_conn, session)
    # The repository's guarded revocation is a no-op on a revoked session.
    assert await _revoke(app_db, session, "password_changed") is False
    # An unguarded re-revocation succeeds without error but rewrites nothing.
    updated = await _sql(
        app_db,
        session.user_ctx(),
        "UPDATE auth_sessions SET revoked_at = now() + interval '1 day', "
        "revoked_reason = 'refresh_reuse' WHERE id = :id",
        id=session.id,
    )
    assert updated == 1
    after = await _row(owner_conn, session)
    assert (after["revoked_at"], after["revoked_reason"]) == (
        original["revoked_at"],
        original["revoked_reason"],
    )
    assert not _authenticates(client, session)


async def test_revoked_session_can_still_be_read_touched_and_audited(
    client: TestClient, app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    session = Session(signup(client))
    await _revoke(app_db, session)
    async with app_db.scoped(session.user_ctx()) as s:
        revoked = (
            await s.execute(
                text("SELECT revoked_reason FROM auth_sessions WHERE id = :id"), {"id": session.id}
            )
        ).scalar_one()
        await repo.touch_session(s, session.id)  # last_used_at is not a revocation column
        await s.execute(
            text(
                "INSERT INTO audit_log (id, tenant_id, actor_type, actor_id, session_id, action, "
                "outcome) VALUES (gen_random_uuid(), :t, 'user', :u, :sid, "
                "'session.revoked_probe', 'success')"
            ),
            {"t": session.tenant_id, "u": session.user_id, "sid": session.id},
        )
    assert revoked == "logout"
    assert (await _row(owner_conn, session))["revoked_reason"] == "logout"


async def test_api_key_revocation_finality_is_unchanged(
    owner_conn: asyncpg.Connection,
) -> None:
    trigger = await owner_conn.fetchrow(
        "SELECT tgenabled::text AS tgenabled, pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgname = 'trg_api_keys_revocation_final'"
    )
    assert trigger is not None
    assert trigger["tgenabled"] == "O"
    assert "BEFORE UPDATE OF revoked_at ON public.api_keys" in trigger["def"]


# ================================================================== approved session operations


async def test_refresh_rotation_still_works_and_reuse_still_revokes(
    client: TestClient, owner_conn: asyncpg.Connection
) -> None:
    session = Session(signup(client))
    first_refresh = client.cookies["nexus_refresh"]
    rotated = client.post("/v1/auth/refresh", headers=csrf_headers(client))
    assert rotated.status_code == 200, rotated.text
    assert (await _row(owner_conn, session))["revoked_at"] is None  # rotation keeps the session
    replace_cookie(client, "nexus_refresh", first_refresh)
    assert client.post("/v1/auth/refresh", headers=csrf_headers(client)).status_code == 401
    row = await _row(owner_conn, session)
    assert row["revoked_at"] is not None
    assert row["revoked_reason"] == "refresh_reuse"
    assert not _authenticates(client, session)
    # Replaying again is safe: still revoked, original reason kept.
    assert client.post("/v1/auth/refresh", headers=csrf_headers(client)).status_code == 401
    assert await _row(owner_conn, session) == row


async def test_logout_still_revokes(client: TestClient, owner_conn: asyncpg.Connection) -> None:
    session = Session(signup(client))
    assert client.post("/v1/auth/logout", headers=csrf_headers(client)).status_code == 204
    row = await _row(owner_conn, session)
    assert row["revoked_reason"] == "logout"
    assert not _authenticates(client, session)


async def test_password_change_still_revokes_other_sessions(
    infra: Infra, owner_conn: asyncpg.Connection
) -> None:
    email = unique_email()
    with app_client(infra.settings()) as c1, app_client(infra.settings()) as c2:
        current = Session(signup(c1, email=email))
        other_body = login(c2, email).json()
        other = Session({**other_body, "tenant": {"id": str(current.tenant_id)}})
        resp = c1.post(
            "/v1/me/password",
            headers=bearer(current.token),
            json={"current_password": PASSWORD, "new_password": "brand new passphrase"},
        )
        assert resp.status_code == 204
        assert _authenticates(c1, current)
        assert not _authenticates(c2, other)
    assert (await _row(owner_conn, current))["revoked_at"] is None
    assert (await _row(owner_conn, other))["revoked_reason"] is not None


# ================================================================== migration paths


async def test_clean_database_has_the_trigger(owner_conn: asyncpg.Connection) -> None:
    """``migrated_postgres`` upgrades an empty database straight to head."""
    trigger = await owner_conn.fetchrow(
        "SELECT tgenabled::text AS tgenabled, pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgname = 'trg_auth_sessions_revocation_final'"
    )
    assert trigger is not None
    assert trigger["tgenabled"] == "O"
    assert "BEFORE UPDATE OF revoked_at, revoked_reason ON public.auth_sessions" in trigger["def"]
    assert "WHEN ((old.revoked_at IS NOT NULL))" in trigger["def"]
    executable = await owner_conn.fetchval(
        "SELECT has_function_privilege('nexus_app', "
        "'public.nexus_session_revocation_final()', 'EXECUTE')"
    )
    assert executable is False


async def test_upgrade_from_0007_protects_existing_revoked_sessions(
    client: TestClient,
    app_db: TenantDatabase,
    owner_conn: asyncpg.Connection,
    migrated_postgres: PostgresInfo,
) -> None:
    """An existing database at 0007 with revoked sessions: before 0008 the runtime role could
    reinstate one; after upgrading, the same rows are protected and their data is intact."""
    session = Session(signup(client))
    await _revoke(app_db, session)
    before = await _row(owner_conn, session)
    cfg = alembic_config(migrated_postgres.owner_url)
    reactivate = "UPDATE auth_sessions SET revoked_at = NULL, revoked_reason = NULL WHERE id = :id"
    await allow_retention_downgrade(migrated_postgres)
    try:
        await asyncio.to_thread(command.downgrade, cfg, "0007")
    finally:
        await allow_retention_downgrade(migrated_postgres, allow=False)
    try:
        # Pre-0008 gap, demonstrated in a transaction that is then rolled back.
        assert await _rowcount_then_roll_back(app_db, session, reactivate) == 1
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    assert await _row(owner_conn, session) == before
    with pytest.raises(DBAPIError, match="session revocation is final"):
        await _sql(app_db, session.user_ctx(), reactivate, id=session.id)
