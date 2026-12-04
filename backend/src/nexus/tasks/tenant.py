"""Tenant tasks (ADR-0018). One reference task in M1; later milestones add their own."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from nexus.core.tenancy import SystemPurpose
from nexus.tasks.tenancy import TenantTaskContext, tenant_task


@tenant_task(
    name="nexus.tenant.diagnostic",
    purpose=SystemPurpose.TASK_TENANT_DIAGNOSTIC,
    enqueue_permission="tenant:read",
)
async def tenant_diagnostic(ctx: TenantTaskContext) -> dict[str, Any]:
    """Read-only end-to-end check of the tenant pipeline: API -> broker -> worker -> RLS."""
    async with ctx.transaction() as s:
        row = (
            await s.execute(
                text(
                    "SELECT t.slug, (SELECT count(*) FROM memberships m WHERE m.tenant_id = t.id "
                    "AND m.status = 'active') AS active_members "
                    "FROM tenants t WHERE t.id = nexus_ctx_tenant()"
                )
            )
        ).one()
    return {
        "tenant_id": str(ctx.tenant_id),
        "slug": str(row.slug),
        "active_members": int(row.active_members),
        "attempt": ctx.attempt,
    }
