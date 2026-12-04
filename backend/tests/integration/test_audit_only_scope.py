"""The approved tenant-less audit-only scope, its guard, and the audit service semantics."""

from __future__ import annotations

import uuid

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nexus.core.audit_capability import issue_audit_capability
from nexus.core.orm import new_uuid7
from nexus.core.tenancy import AuditOnlyCapability, TenantDatabase, UnscopedDatabaseAccessError
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from tests.integration.auth_support import audit_actions
from tests.integration.helpers import create_org, tctx

INSERT = (
    "INSERT INTO audit_log (id, actor_type, action, outcome) "
    "VALUES (:id, 'anonymous', 'auth.login.failed', 'failure')"
)


def test_capability_cannot_be_forged() -> None:
    with pytest.raises(PermissionError):
        AuditOnlyCapability()
    with pytest.raises(PermissionError):
        AuditOnlyCapability(_proof=object())


async def test_audit_only_requires_capability(app_db: TenantDatabase) -> None:
    with pytest.raises(TypeError):
        async with app_db.audit_only(object()):  # type: ignore[arg-type]
            pass


async def test_audit_only_allows_tenantless_audit_insert(
    app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    event_id = new_uuid7()
    async with app_db.audit_only(issue_audit_capability()) as s:
        await s.execute(text(INSERT), {"id": event_id})
    rows = await audit_actions(owner_conn, None)
    assert any(r["action"] == "auth.login.failed" for r in rows)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM audit_log",
        "SELECT * FROM users",
        "INSERT INTO users (id, email) VALUES (gen_random_uuid(), 'x@example.com')",
        "UPDATE audit_log SET outcome = 'success'",
        "SELECT set_config('app.tenant_id', 'x', true)",
        "INSERT INTO audit_log (id, actor_type, action, outcome) VALUES "
        "(gen_random_uuid(), 'anonymous', 'a.b', 'failure'); DELETE FROM users",
    ],
)
async def test_guard_blocks_everything_but_audit_inserts(app_db: TenantDatabase, sql: str) -> None:
    with pytest.raises(UnscopedDatabaseAccessError, match="audit-only"):
        async with app_db.audit_only(issue_audit_capability()) as s:
            await s.execute(text(sql))


async def test_database_rejects_tenant_rows_even_through_audit_scope(
    app_db: TenantDatabase,
) -> None:
    org = await create_org(app_db, "aud-scope")
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_db.audit_only(issue_audit_capability()) as s:
            await s.execute(
                text("INSERT INTO audit_log (id, tenant_id, actor_type, action, outcome) "
                     "VALUES (:id, :t, 'anonymous', 'auth.login.failed', 'failure')"),
                {"id": new_uuid7(), "t": org.tenant_id},
            )  # fmt: skip


# ---------------------------------------------------------------- audit service


async def test_service_redacts_and_bounds_details(
    app_db: TenantDatabase, owner_conn: asyncpg.Connection
) -> None:
    org = await create_org(app_db, "aud-svc")
    service = AuditService(app_db)
    async with app_db.scoped(tctx(org.tenant_id, org.owner_id)) as s:
        await service.record(
            s, tenant_id=org.tenant_id, meta=RequestMeta("203.0.113.5", "UA", "req-1"),
            event=AuditEvent("tenant.updated", "success", "user", actor_id=org.owner_id,
                             details={"password": "hunter2-secret", "note": "x" * 9000}),
        )  # fmt: skip
        await service.record(
            s, tenant_id=org.tenant_id, meta=RequestMeta(request_id="bad id\ninjected"),
            event=AuditEvent("tenant.read", "success", "user", actor_id=org.owner_id,
                             details={"api_key": "nx_live_abc_def", "keep": "visible"}),
        )  # fmt: skip
    rows = await audit_actions(owner_conn, org.tenant_id)
    updated = next(r for r in rows if r["action"] == "tenant.updated")
    assert "_truncated" in updated["details"]  # oversized details never fail the action
    read = next(r for r in rows if r["action"] == "tenant.read")
    assert "nx_live_abc_def" not in read["details"]
    assert "visible" in read["details"]


async def test_independent_and_unattributed_writes_never_raise(
    app_db: TenantDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    service = AuditService(app_db)
    bad = AuditEvent("Not A Valid Action", "nonsense", "anonymous")  # violates CHECKs
    ghost = tctx(uuid.uuid4(), None)  # tenant does not exist -> FK violation
    assert await service.record_unattributed(bad, RequestMeta()) is False
    assert await service.record_independent(ghost, AuditEvent("a.b", "denied", "system"),
                                            RequestMeta()) is False  # fmt: skip
    # Secondary record (ADR-0013): an ERROR log with metadata only, for each failed write.
    failures = [r for r in caplog.records if "audit_write_failed" in str(r.msg)]
    assert len(failures) == 2
    assert all(r.levelname == "ERROR" for r in failures)
