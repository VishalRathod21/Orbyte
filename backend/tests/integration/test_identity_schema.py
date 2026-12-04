"""Migration 0003 security tests: RLS, grants, constraints, triggers, seeds, pre-auth lookups.

Application-side statements run as the restricted ``nexus_app`` role through ``TenantDatabase``
(the same gateway the app uses). Owner-only setup and catalog inspection use ``nexus_owner``.
"""

from __future__ import annotations

import re
import secrets
import uuid

import asyncpg
import pytest
from sqlalchemy import text

from nexus.core.orm import new_uuid7
from nexus.core.tenancy import (
    PreauthLookup,
    TenantDatabase,
    _issue_verified_credential,
)
from tests.integration.conftest import PostgresInfo, run_bootstrap
from tests.integration.helpers import (
    ADMIN,
    APPROVER,
    DEVELOPER,
    MEMBER,
    OWNER,
    VIEWER,
    Org,
    add_membership,
    api_prefix,
    create_org,
    create_user_in,
    expect_pg,
    run,
    tctx,
    unique,
    values,
)

IDENTITY_TABLES = (
    "tenants", "users", "roles", "role_permissions", "memberships",
    "auth_sessions", "refresh_tokens", "invitations", "api_keys",
)  # fmt: skip
TENANT_SCOPED_TABLES = ("memberships", "auth_sessions", "refresh_tokens", "invitations", "api_keys")


# The approved permission matrix (plan §18.4a), restated independently as the test oracle.
_READ = {"tenant:read", "members:read", "roles:read"}
EXPECTED_MATRIX: dict[str, tuple[int, set[str]]] = {
    "owner": (100, _READ | {
        "tenant:update", "tenant:transfer_ownership", "members:manage", "apikeys:manage",
        "audit:read", "documents:read", "documents:write", "chat:use", "agents:read",
        "agents:run", "agents:manage", "approvals:decide", "tools:manage", "gateway:use",
        "gateway:configure", "evals:read", "evals:write", "billing:read", "observability:read",
    }),
    "admin": (80, _READ | {
        "tenant:update", "members:manage", "apikeys:manage", "audit:read", "documents:read",
        "documents:write", "chat:use", "agents:read", "agents:run", "agents:manage",
        "approvals:decide", "tools:manage", "gateway:use", "gateway:configure", "evals:read",
        "evals:write", "billing:read", "observability:read",
    }),
    "developer": (60, _READ | {
        "apikeys:manage", "documents:read", "documents:write", "chat:use", "agents:read",
        "agents:run", "agents:manage", "tools:manage", "gateway:use", "gateway:configure",
        "evals:read", "evals:write", "observability:read",
    }),
    "member": (40, _READ | {
        "documents:read", "documents:write", "chat:use", "agents:read", "agents:run",
        "gateway:use", "evals:read",
    }),
    "approver": (30, _READ | {"documents:read", "chat:use", "agents:read", "approvals:decide"}),
    "viewer": (10, _READ | {"documents:read", "chat:use", "agents:read"}),
}  # fmt: skip

RLS_VIOLATION = re.compile(r"row-level security")


@pytest.fixture
async def two_orgs(app_db: TenantDatabase) -> tuple[Org, Org]:
    return await create_org(app_db, "alpha"), await create_org(app_db, "bravo")


# ============================================================================ catalog & seeds


async def test_every_application_table_has_rls_enabled_and_forced(
    owner_conn: asyncpg.Connection,
) -> None:
    rows = await owner_conn.fetch(
        """
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version'
        """
    )
    tables = {r["relname"]: r for r in rows}
    assert set(IDENTITY_TABLES) <= set(tables)
    unprotected = [
        n for n, r in tables.items() if not (r["relrowsecurity"] and r["relforcerowsecurity"])
    ]
    assert unprotected == [], f"tables without ENABLE+FORCE RLS: {unprotected}"


async def test_tables_with_tenant_id_column_are_all_forced(owner_conn: asyncpg.Connection) -> None:
    rows = await owner_conn.fetch(
        """
        SELECT c.relname, c.relforcerowsecurity
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND a.attname = 'tenant_id' AND c.relkind = 'r'
          AND NOT a.attisdropped
        """
    )
    assert {r["relname"] for r in rows} >= {"roles", *TENANT_SCOPED_TABLES}
    assert all(r["relforcerowsecurity"] for r in rows)


async def test_system_role_seed_matches_approved_matrix(owner_conn: asyncpg.Connection) -> None:
    assert await _role_matrix(owner_conn) == EXPECTED_MATRIX
    ids = dict(await owner_conn.fetch("SELECT name, id FROM roles WHERE tenant_id IS NULL"))
    assert ids == {"owner": OWNER, "admin": ADMIN, "developer": DEVELOPER, "member": MEMBER,
                   "approver": APPROVER, "viewer": VIEWER}  # fmt: skip


async def _role_matrix(conn: asyncpg.Connection) -> dict[str, tuple[int, set[str]]]:
    rows = await conn.fetch(
        "SELECT r.name, r.rank, array_agg(p.permission) AS perms FROM roles r "
        "JOIN role_permissions p ON p.role_id = r.id WHERE r.tenant_id IS NULL "
        "GROUP BY r.name, r.rank"
    )
    return {r["name"]: (r["rank"], set(r["perms"])) for r in rows}


async def test_seed_is_idempotent_and_converges(owner_conn: asyncpg.Connection) -> None:
    before = await owner_conn.fetchval("SELECT count(*) FROM role_permissions")
    await owner_conn.execute("SELECT nexus_seed_system_roles()")
    await owner_conn.execute("SELECT nexus_seed_system_roles()")
    assert await owner_conn.fetchval("SELECT count(*) FROM role_permissions") == before
    assert await _role_matrix(owner_conn) == EXPECTED_MATRIX
    # Drift (removed + extra permission, changed rank) is repaired by re-running the seed.
    async with owner_conn.transaction():
        await owner_conn.execute(
            "DELETE FROM role_permissions WHERE role_id = $1 AND permission = 'tenant:read'", VIEWER
        )
        await owner_conn.execute(
            "INSERT INTO role_permissions VALUES ($1, 'members:manage')", VIEWER
        )
        await owner_conn.execute("UPDATE roles SET rank = 999 WHERE id = $1", VIEWER)
    assert await _role_matrix(owner_conn) != EXPECTED_MATRIX
    await owner_conn.execute("SELECT nexus_seed_system_roles()")
    assert await _role_matrix(owner_conn) == EXPECTED_MATRIX


async def test_duplicate_global_role_name_rejected(owner_conn: asyncpg.Connection) -> None:
    with pytest.raises(asyncpg.UniqueViolationError, match="uq_roles_tenant_id_name"):
        await owner_conn.execute(
            "INSERT INTO roles (id, tenant_id, name, rank) VALUES ($1, NULL, 'owner', 1)",
            new_uuid7(),
        )


async def test_duplicate_tenant_role_name_rejected_but_reusable_across_tenants(
    owner_conn: asyncpg.Connection, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    insert = "INSERT INTO roles (id, tenant_id, name, rank) VALUES ($1, $2, 'auditor', 20)"
    await owner_conn.execute(insert, new_uuid7(), a.tenant_id)
    with pytest.raises(asyncpg.UniqueViolationError, match="uq_roles_tenant_id_name"):
        await owner_conn.execute(insert, new_uuid7(), a.tenant_id)
    await owner_conn.execute(insert, new_uuid7(), b.tenant_id)  # other tenant: allowed


# ============================================================================ grants


async def test_app_role_has_no_delete_truncate_or_ddl_privileges(
    owner_conn: asyncpg.Connection,
) -> None:
    for table in IDENTITY_TABLES:
        for privilege in ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            granted = await owner_conn.fetchval(
                "SELECT has_table_privilege('nexus_app', $1, $2)", f"public.{table}", privilege
            )
            assert granted is False, f"nexus_app has {privilege} on {table}"
        assert await owner_conn.fetchval(
            "SELECT has_table_privilege('nexus_app', $1, 'SELECT')", f"public.{table}"
        )


EXPECTED_COLUMN_GRANTS: dict[str, dict[str, set[str]]] = {
    "tenants": {"INSERT": {"id", "slug", "name", "settings", "created_at", "updated_at"},
                "UPDATE": {"name", "settings"}},
    "users": {"INSERT": {"id", "email", "password_hash", "full_name", "created_at", "updated_at"},
              "UPDATE": {"password_hash", "full_name", "last_login_at"}},
    "roles": {"INSERT": set(), "UPDATE": set()},
    "role_permissions": {"INSERT": set(), "UPDATE": set()},
    "memberships": {"INSERT": {"id", "tenant_id", "user_id", "role_id", "status", "created_at",
                               "updated_at"},
                    "UPDATE": {"role_id", "status", "last_accessed_at"}},
    "auth_sessions": {"INSERT": {"id", "tenant_id", "user_id", "created_at", "last_used_at",
                                 "expires_at", "ip", "user_agent"},
                      "UPDATE": {"last_used_at", "revoked_at", "revoked_reason"}},
    "refresh_tokens": {"INSERT": {"id", "tenant_id", "session_id", "token_hash", "expires_at",
                                  "created_at"},
                       "UPDATE": {"used_at", "replaced_by"}},
    "invitations": {"INSERT": {"id", "tenant_id", "email", "role_id", "token_hash", "invited_by",
                               "expires_at", "created_at"},
                    "UPDATE": {"accepted_at", "accepted_by", "revoked_at"}},
    "api_keys": {"INSERT": {"id", "tenant_id", "name", "prefix", "key_hash", "role_id",
                            "created_by", "expires_at", "created_at"},
                 "UPDATE": {"last_used_at", "revoked_at"}},
}  # fmt: skip


async def test_column_level_write_grants_are_exactly_as_designed(
    owner_conn: asyncpg.Connection,
) -> None:
    for table, expected in EXPECTED_COLUMN_GRANTS.items():
        for privilege, columns in expected.items():
            rows = await owner_conn.fetch(
                "SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass AND attnum > 0 "
                "AND NOT attisdropped AND has_column_privilege('nexus_app', attrelid, attnum, $2)",
                f"public.{table}", privilege,
            )  # fmt: skip
            assert {r["attname"] for r in rows} == columns, f"{table} {privilege}"


async def test_bootstrap_rerun_does_not_widen_identity_grants(
    migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    """Regression: bootstrap.sql once re-granted table-wide DML on re-run, undoing 0003's
    least-privilege grants. A re-run must leave every identity grant exactly as designed."""
    await run_bootstrap(migrated_postgres)
    await run_bootstrap(migrated_postgres)
    await test_app_role_has_no_delete_truncate_or_ddl_privileges(owner_conn)
    await test_column_level_write_grants_are_exactly_as_designed(owner_conn)


async def test_app_cannot_run_seed_function(
    app_db: TenantDatabase, owner_conn: asyncpg.Connection, two_orgs: tuple[Org, Org]
) -> None:
    assert not await owner_conn.fetchval(
        "SELECT has_function_privilege('nexus_app', 'public.nexus_seed_system_roles()', 'EXECUTE')"
    )
    async with expect_pg("42501", "permission denied"):
        await run(app_db, tctx(two_orgs[0].tenant_id, None), "SELECT nexus_seed_system_roles()")


@pytest.mark.parametrize(
    ("label", "sql"),
    [
        ("self-escalate platform admin",
         "UPDATE users SET is_platform_admin = true WHERE id = :owner"),
        ("re-enable/disable own status", "UPDATE users SET status = 'active' WHERE id = :owner"),
        ("change own email", "UPDATE users SET email = 'x@example.com' WHERE id = :owner"),
        ("unsuspend tenant", "UPDATE tenants SET status = 'active' WHERE id = :tenant"),
        ("change plan", "UPDATE tenants SET plan = 'enterprise' WHERE id = :tenant"),
        ("rename slug", "UPDATE tenants SET slug = 'taken' WHERE id = :tenant"),
        ("move membership to another tenant",
         "UPDATE memberships SET tenant_id = :tenant WHERE user_id = :owner"),
        ("reassign membership user", "UPDATE memberships SET user_id = :owner"),
        ("rewrite token hash", "UPDATE refresh_tokens SET token_hash = :h"),
        ("rewrite api key hash", "UPDATE api_keys SET key_hash = :h"),
        ("escalate api key role", "UPDATE api_keys SET role_id = :owner_role"),
        ("delete users", "DELETE FROM users WHERE id = :owner"),
        ("delete memberships", "DELETE FROM memberships"),
        ("delete tenant", "DELETE FROM tenants WHERE id = :tenant"),
        ("delete sessions", "DELETE FROM auth_sessions"),
        ("delete tokens", "DELETE FROM refresh_tokens"),
        ("truncate users", "TRUNCATE users"),
        ("create role", "INSERT INTO roles (id, name, rank) VALUES (gen_random_uuid(), 'x1', 1)"),
        ("grant permission",
         "INSERT INTO role_permissions VALUES ('00000000-0000-7000-8000-000000000106', 'a:b')"),
        ("modify role rank", "UPDATE roles SET rank = 1000"),
        ("insert platform admin",
         "INSERT INTO users (id, email, is_platform_admin) "
         "VALUES (gen_random_uuid(), 'pa@example.com', true)"),
    ],
)  # fmt: skip
async def test_app_role_cannot_perform_privileged_writes(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], label: str, sql: str
) -> None:
    a = two_orgs[0]
    params = {"owner": a.owner_id, "tenant": a.tenant_id, "h": secrets.token_bytes(32),
              "owner_role": OWNER}  # fmt: skip
    used = {k: v for k, v in params.items() if f":{k}" in sql}
    async with expect_pg("42501", "permission denied"):
        await run(app_db, tctx(a.tenant_id, a.owner_id), sql, **used)


# ============================================================================ isolation


async def test_tenant_sees_only_its_own_rows(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    ctx_a = tctx(a.tenant_id, a.owner_id)
    async with app_db.scoped(ctx_a) as s:
        for table in TENANT_SCOPED_TABLES:
            tenants = set((await s.execute(text(f"SELECT tenant_id FROM {table}"))).scalars())
            assert tenants == {a.tenant_id}, table
        assert set((await s.execute(text("SELECT id FROM tenants"))).scalars()) == {a.tenant_id}
        assert set((await s.execute(text("SELECT id FROM users"))).scalars()) == {a.owner_id}
        for sql, b_value in [
            ("SELECT count(*) FROM tenants WHERE id = :v", b.tenant_id),
            ("SELECT count(*) FROM users WHERE id = :v", b.owner_id),
            ("SELECT count(*) FROM auth_sessions WHERE id = :v", b.session_id),
            ("SELECT count(*) FROM refresh_tokens WHERE token_hash = :v", b.token_hash),
            ("SELECT count(*) FROM invitations WHERE token_hash = :v", b.invitation_hash),
            ("SELECT count(*) FROM api_keys WHERE prefix = :v", b.api_key_prefix),
        ]:
            assert (await s.execute(text(sql), {"v": b_value})).scalar() == 0, sql


async def test_shared_user_visible_only_where_member(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    shared, _ = await create_user_in(app_db, a.tenant_id, VIEWER)
    await add_membership(app_db, b.tenant_id, shared, MEMBER)
    b_only, _ = await create_user_in(app_db, b.tenant_id, MEMBER)
    seen_by_a = set(await values(app_db, tctx(a.tenant_id, a.owner_id), "SELECT id FROM users"))
    assert seen_by_a == {a.owner_id, shared}
    assert b_only not in seen_by_a


@pytest.mark.parametrize(
    ("table", "columns"),
    [
        ("memberships", "(id, tenant_id, user_id, role_id) VALUES (:id, :bt, :bu, :member)"),
        ("auth_sessions",
         "(id, tenant_id, user_id, expires_at) VALUES (:id, :bt, :au, now() + interval '1 day')"),
        ("refresh_tokens", "(id, tenant_id, session_id, token_hash, expires_at) "
                           "VALUES (:id, :bt, :bs, :h, now() + interval '1 day')"),
        ("invitations", "(id, tenant_id, email, role_id, token_hash, invited_by, expires_at) "
                        "VALUES (:id, :bt, 'x@example.com', :member, :h, :bu, "
                        "now() + interval '1 day')"),
        ("api_keys", "(id, tenant_id, name, prefix, key_hash, role_id, created_by) "
                     "VALUES (:id, :bt, 'k', :p, :h, :dev, :bu)"),
        ("tenants", "(id, slug, name) VALUES (:bt2, :slug, 'forged')"),
    ],
)  # fmt: skip
async def test_cross_tenant_insert_rejected_by_rls(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], table: str, columns: str
) -> None:
    a, b = two_orgs
    params = {"id": new_uuid7(), "bt": b.tenant_id, "bu": b.owner_id, "au": a.owner_id,
              "bs": b.session_id, "h": secrets.token_bytes(32), "p": api_prefix(),
              "member": MEMBER, "dev": DEVELOPER, "bt2": new_uuid7(),
              "slug": unique("forged")}  # fmt: skip
    used = {k: v for k, v in params.items() if f":{k}" in columns}
    # Role-bearing tables are now rejected even earlier by the 0006 authority trigger (BEFORE
    # triggers run before RLS WITH CHECK): the actor is not a member of tenant B. Same SQLSTATE;
    # RLS alone still rejects these rows (proven by the RLS mutation tests).
    expected = "row-level security|not an active member of this tenant"
    async with expect_pg("42501", expected):
        await run(app_db, tctx(a.tenant_id, a.owner_id), f"INSERT INTO {table} {columns}", **used)


@pytest.mark.parametrize(
    ("sql", "key"),
    [
        ("UPDATE tenants SET name = 'pwned' WHERE id = :v", "tenant_id"),
        ("UPDATE users SET full_name = 'pwned' WHERE id = :v", "owner_id"),
        ("UPDATE memberships SET status = 'revoked' WHERE tenant_id = :v", "tenant_id"),
        ("UPDATE memberships SET role_id = '00000000-0000-7000-8000-000000000106' "
         "WHERE tenant_id = :v", "tenant_id"),
        ("UPDATE auth_sessions SET revoked_at = now(), revoked_reason = 'pwned' WHERE id = :v",
         "session_id"),
        ("UPDATE refresh_tokens SET used_at = now() WHERE id = :v", "token_id"),
        ("UPDATE invitations SET revoked_at = now() WHERE id = :v", "invitation_id"),
        ("UPDATE api_keys SET revoked_at = now() WHERE id = :v", "api_key_id"),
    ],
)  # fmt: skip
async def test_cross_tenant_update_affects_nothing(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], sql: str, key: str
) -> None:
    a, b = two_orgs
    result = await run(app_db, tctx(a.tenant_id, a.owner_id), sql, v=getattr(b, key))
    assert result.rowcount == 0
    # B's data is untouched (checked in B's own context).
    ctx_b = tctx(b.tenant_id, b.owner_id)
    assert await values(app_db, ctx_b, "SELECT name FROM tenants") == ["BRAVO"]
    assert await values(app_db, ctx_b, "SELECT status FROM memberships") == ["active"]
    assert await values(app_db, ctx_b, "SELECT revoked_at FROM auth_sessions") == [None]
    assert await values(app_db, ctx_b, "SELECT used_at FROM refresh_tokens") == [None]
    assert await values(app_db, ctx_b, "SELECT revoked_at FROM api_keys") == [None]


async def test_deletes_are_impossible_even_within_own_tenant(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a = two_orgs[0]
    for table in IDENTITY_TABLES:
        async with expect_pg("42501", "permission denied"):
            await run(app_db, tctx(a.tenant_id, a.owner_id), f"DELETE FROM {table}")


# ============================================================================ missing / bad context


async def test_missing_context_exposes_no_identity_rows(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    """A pre-auth scope for an unknown email has no tenant/user context at all."""
    async with app_db.preauth(PreauthLookup.login_email("nobody@example.invalid")) as s:
        for table in ("tenants", "users", *TENANT_SCOPED_TABLES):
            assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar() == 0, table
        # Only the global, non-sensitive system role catalog is visible without context.
        roles = (await s.execute(text("SELECT tenant_id FROM roles"))).scalars().all()
        assert roles
        assert all(t is None for t in roles)


@pytest.mark.parametrize("bogus", ["", "garbage", "' OR 1=1 --", "%", str(uuid.uuid4())])
async def test_malformed_or_foreign_context_exposes_nothing(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], bogus: str
) -> None:
    a = two_orgs[0]
    async with app_db.scoped(tctx(a.tenant_id, a.owner_id)) as s:
        await s.execute(
            text(
                "SELECT set_config('app.tenant_id', :v, true), set_config('app.user_id', :v, true)"
            ),
            {"v": bogus},
        )
        for table in ("tenants", "users", *TENANT_SCOPED_TABLES):
            assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar() == 0, table
        tenant_roles = "SELECT count(*) FROM roles WHERE tenant_id IS NOT NULL"
        assert (await s.execute(text(tenant_roles))).scalar() == 0


# ============================================================================ integrity


async def test_refresh_token_cannot_reference_another_tenants_session(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    async with expect_pg("23503", "fk_refresh_tokens_session"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "INSERT INTO refresh_tokens (id, tenant_id, session_id, token_hash, expires_at) "
            "VALUES (:id, :at, :bs, :h, now() + interval '1 day')",
            id=new_uuid7(), at=a.tenant_id, bs=b.session_id, h=secrets.token_bytes(32),
        )  # fmt: skip


async def test_refresh_token_replacement_cannot_cross_tenants(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    async with expect_pg("23503", "fk_refresh_tokens_replaced_by"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "UPDATE refresh_tokens SET used_at = now(), replaced_by = :b WHERE id = :a",
            a=a.token_id, b=b.token_id,
        )  # fmt: skip
    async with expect_pg("23514", "ck_refresh_tokens_replacement"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "UPDATE refresh_tokens SET replaced_by = id WHERE id = :a", a=a.token_id,
        )  # fmt: skip


async def test_session_requires_membership_in_its_tenant(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    # Context (tenant A, user = B's owner) passes RLS, but B's owner is not a member of A.
    async with expect_pg("23503", "fk_auth_sessions_membership"):
        await run(
            app_db, tctx(a.tenant_id, b.owner_id),
            "INSERT INTO auth_sessions (id, tenant_id, user_id, expires_at) "
            "VALUES (:id, :t, :u, now() + interval '1 day')",
            id=new_uuid7(), t=a.tenant_id, u=b.owner_id,
        )  # fmt: skip


async def test_inviter_and_key_creator_must_be_members(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    async with expect_pg("23503", "fk_invitations_inviter"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
            "expires_at) VALUES (:id, :t, 'x@example.com', :r, :h, :by, now() + interval '1 day')",
            id=new_uuid7(), t=a.tenant_id, r=MEMBER, h=secrets.token_bytes(32), by=b.owner_id,
        )  # fmt: skip
    async with expect_pg("23503", "fk_api_keys_creator"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, created_by) "
            "VALUES (:id, :t, 'k', :p, :h, :r, :by)",
            id=new_uuid7(), t=a.tenant_id, p=api_prefix(), h=secrets.token_bytes(32),
            r=DEVELOPER, by=b.owner_id,
        )  # fmt: skip


async def test_cross_tenant_role_assignment_rejected(
    app_db: TenantDatabase, owner_conn: asyncpg.Connection, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    b_role = new_uuid7()
    await owner_conn.execute(
        "INSERT INTO roles (id, tenant_id, name, rank) VALUES ($1, $2, 'b_custom', 20)",
        b_role, b.tenant_id,
    )  # fmt: skip
    ctx_a = tctx(a.tenant_id, a.owner_id)
    # 1. App in tenant A cannot see (and therefore cannot assign) tenant B's role.
    async with expect_pg("23503", "not available to this tenant"):
        await run(
            app_db, ctx_a,
            "INSERT INTO memberships (id, tenant_id, user_id, role_id) VALUES (:id, :t, :u, :r)",
            id=new_uuid7(), t=a.tenant_id, u=b.owner_id, r=b_role,
        )  # fmt: skip
    async with expect_pg("23503", "not available to this tenant"):
        await run(app_db, ctx_a, "UPDATE memberships SET role_id = :r WHERE user_id = :u",
                  r=b_role, u=a.owner_id)  # fmt: skip
    async with expect_pg("23503", "not available to this tenant"):
        await run(
            app_db, ctx_a,
            "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
            "expires_at) VALUES (:id, :t, 'y@example.com', :r, :h, :by, now() + interval '1 day')",
            id=new_uuid7(), t=a.tenant_id, r=b_role, h=secrets.token_bytes(32), by=a.owner_id,
        )  # fmt: skip
    # 2. Even a caller that CAN see B's role (the migration role) cannot attach it to tenant A.
    with pytest.raises(asyncpg.ForeignKeyViolationError, match="different tenant"):  # noqa: PT012
        async with owner_conn.transaction():
            await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)",
                                     str(a.tenant_id))  # fmt: skip
            await owner_conn.execute(
                "UPDATE memberships SET role_id = $1 WHERE tenant_id = $2", b_role, a.tenant_id
            )


@pytest.mark.parametrize("role", [OWNER, ADMIN, APPROVER])
async def test_api_keys_restricted_to_developer_member_viewer(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], role: uuid.UUID
) -> None:
    a = two_orgs[0]
    async with expect_pg("23514", "developer, member or viewer"):
        await run(
            app_db, tctx(a.tenant_id, a.owner_id),
            "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, role_id, created_by) "
            "VALUES (:id, :t, 'k', :p, :h, :r, :by)",
            id=new_uuid7(), t=a.tenant_id, p=api_prefix(), h=secrets.token_bytes(32), r=role,
            by=a.owner_id,
        )  # fmt: skip


async def test_value_constraints(app_db: TenantDatabase) -> None:
    tenant_id, user_id = new_uuid7(), new_uuid7()
    ctx = tctx(tenant_id, user_id)
    async with expect_pg("23514", "ck_tenants_slug_format"):  # citext must still be lowercase
        await run(app_db, ctx,
                  "INSERT INTO tenants (id, slug, name) VALUES (:id, 'Upper-Case', 'x')",
                  id=tenant_id)  # fmt: skip
    async with expect_pg("23514", "ck_users_password_hash"):  # plaintext can never be stored
        await run(app_db, ctx,
                  "INSERT INTO users (id, email, password_hash) VALUES (:id, 'p@example.com', "
                  "'hunter2-plaintext')", id=user_id)  # fmt: skip
    async with expect_pg("23514", "ck_users_email"):
        await run(app_db, ctx, "INSERT INTO users (id, email) VALUES (:id, 'not-an-email')",
                  id=user_id)  # fmt: skip


async def test_email_uniqueness_is_case_insensitive(app_db: TenantDatabase) -> None:
    org = await create_org(app_db, "charlie")
    other = new_uuid7()
    async with expect_pg("23505", "uq_users_email"):
        await run(app_db, tctx(org.tenant_id, other),
                  "INSERT INTO users (id, email) VALUES (:id, :e)",
                  id=other, e=org.owner_email.upper())  # fmt: skip


async def test_one_pending_invitation_per_email(app_db: TenantDatabase) -> None:
    org = await create_org(app_db, "delta")
    insert = (
        "INSERT INTO invitations (id, tenant_id, email, role_id, token_hash, invited_by, "
        "expires_at) VALUES (:id, :t, 'dup@example.com', :r, :h, :by, now() + interval '1 day')"
    )
    ctx = tctx(org.tenant_id, org.owner_id)
    params = {"t": org.tenant_id, "r": MEMBER, "by": org.owner_id}
    await run(app_db, ctx, insert, id=new_uuid7(), h=secrets.token_bytes(32), **params)
    async with expect_pg("23505", "uq_invitations_pending_email"):
        await run(app_db, ctx, insert, id=new_uuid7(), h=secrets.token_bytes(32), **params)


async def test_updated_at_trigger(app_db: TenantDatabase) -> None:
    org = await create_org(app_db, "echo")
    ctx = tctx(org.tenant_id, org.owner_id)
    before = (
        await values(app_db, ctx, "SELECT updated_at FROM users WHERE id = :u", u=org.owner_id)
    )[0]
    await run(app_db, ctx, "UPDATE users SET full_name = 'renamed' WHERE id = :u", u=org.owner_id)
    after = (
        await values(app_db, ctx, "SELECT updated_at FROM users WHERE id = :u", u=org.owner_id)
    )[0]
    assert after > before


# ============================================================================ pre-auth lookups


async def test_preauth_email_lookup_sees_exactly_one_user(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, _ = two_orgs
    async with app_db.preauth(PreauthLookup.login_email(a.owner_email.upper())) as s:
        users = (await s.execute(text("SELECT id FROM users"))).scalars().all()
        assert users == [a.owner_id]  # citext: case-insensitive exact match, nobody else
        for table in ("tenants", *TENANT_SCOPED_TABLES):
            assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar() == 0, table


async def test_preauth_membership_lookup_lists_only_active_memberships_of_that_user(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    shared, _ = await create_user_in(app_db, a.tenant_id, VIEWER)
    await add_membership(app_db, b.tenant_id, shared, MEMBER)
    third = await create_org(app_db, "foxtrot")
    await add_membership(app_db, third.tenant_id, shared, MEMBER)
    # Revoked by that tenant's owner (an actorless runtime context may not: migration 0007).
    await run(app_db, tctx(third.tenant_id, third.owner_id),
              "UPDATE memberships SET status = 'revoked' WHERE user_id = :u", u=shared)  # fmt: skip

    lookup = PreauthLookup.user_memberships(_issue_verified_credential(shared))
    async with app_db.preauth(lookup) as s:
        member_of = set((await s.execute(text("SELECT tenant_id FROM memberships"))).scalars())
        tenants = set((await s.execute(text("SELECT id FROM tenants"))).scalars())
        users = (await s.execute(text("SELECT id FROM users"))).scalars().all()
        sessions = (await s.execute(text("SELECT count(*) FROM auth_sessions"))).scalar()
    assert member_of == {a.tenant_id, b.tenant_id}  # revoked membership in `third` hidden
    assert tenants == {a.tenant_id, b.tenant_id}
    assert users == [shared]  # not the co-members of those tenants
    assert sessions == 0


@pytest.mark.parametrize("kind", ["refresh", "invitation", "api_key"])
async def test_preauth_token_lookups_see_exactly_one_row(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], kind: str
) -> None:
    a, _ = two_orgs
    lookup, table, expected = {
        "refresh": (PreauthLookup.refresh_token_hash(a.token_hash), "refresh_tokens", a.token_id),
        "invitation": (PreauthLookup.invitation_token_hash(a.invitation_hash), "invitations",
                       a.invitation_id),
        "api_key": (PreauthLookup.api_key_prefix(a.api_key_prefix), "api_keys", a.api_key_id),
    }[kind]  # fmt: skip
    async with app_db.preauth(lookup) as s:
        assert (await s.execute(text(f"SELECT id FROM {table}"))).scalars().all() == [expected]
        others = [t for t in TENANT_SCOPED_TABLES if t != table]
        for other in (*others, "tenants", "users"):
            assert (await s.execute(text(f"SELECT count(*) FROM {other}"))).scalar() == 0, other


async def test_preauth_value_is_inert_inside_tenant_context(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org]
) -> None:
    a, b = two_orgs
    async with app_db.scoped(tctx(a.tenant_id, a.owner_id)) as s:
        await s.execute(
            text("SELECT set_config('app.preauth_email', :e, true)"), {"e": b.owner_email}
        )
        await s.execute(text("SELECT set_config('app.preauth_refresh_token_hash', :h, true)"),
                        {"h": b.token_hash.hex()})  # fmt: skip
        assert (await s.execute(text("SELECT count(*) FROM users WHERE id = :u"),
                                {"u": b.owner_id})).scalar() == 0  # fmt: skip
        assert (await s.execute(text("SELECT count(*) FROM refresh_tokens WHERE id = :t"),
                                {"t": b.token_id})).scalar() == 0  # fmt: skip


@pytest.mark.parametrize("value", ["%", "_", "*", "' OR '1'='1", "%@example.com"])
async def test_preauth_wildcards_match_nothing(
    app_db: TenantDatabase, two_orgs: tuple[Org, Org], value: str
) -> None:
    async with app_db.preauth(PreauthLookup.login_email("x@example.com")) as s:
        await s.execute(text("SELECT set_config('app.preauth_email', :v, true)"), {"v": value})
        await s.execute(text("SELECT set_config('app.preauth_api_key_prefix', :v, true)"),
                        {"v": value})  # fmt: skip
        assert (await s.execute(text("SELECT count(*) FROM users"))).scalar() == 0
        assert (await s.execute(text("SELECT count(*) FROM api_keys"))).scalar() == 0


async def test_preauth_cannot_write(app_db: TenantDatabase, two_orgs: tuple[Org, Org]) -> None:
    a = two_orgs[0]
    lookup = PreauthLookup.refresh_token_hash(a.token_hash)
    async with expect_pg("25006", "read-only"), app_db.preauth(lookup) as s:
        await s.execute(text("UPDATE refresh_tokens SET used_at = now() WHERE id = :i"),
                            {"i": a.token_id})  # fmt: skip
