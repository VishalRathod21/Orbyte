"""The workspace overview for owners and admins (Phase 9, ADR-0048).

Counts only, never content: members by role, documents by ingestion status and trust level,
agents and their recent runs, pending approvals, tools, evaluations, model usage over the last
30 days, and the workspace's policy switches. Every query runs in the caller's tenant context
(RLS) and filters on ``nexus_ctx_tenant()``.
"""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession
from nexus.modules.gateway import usage as gateway_usage

USAGE_DAYS: Final = 30
POLICY_KEYS: Final = (
    "external_inference_enabled", "quality_models_enabled", "agents_enabled", "tools_enabled",
)  # fmt: skip

_MEMBERS = text(
    "SELECT r.name AS role, count(*) AS n FROM memberships m JOIN roles r ON r.id = m.role_id "
    "WHERE m.tenant_id = nexus_ctx_tenant() AND m.status = 'active' GROUP BY r.name"
)
_DOCUMENTS = text(
    "SELECT coalesce(i.status, 'pending') AS status, count(*) AS n FROM documents d "
    "LEFT JOIN document_ingestions i ON i.tenant_id = d.tenant_id AND i.document_id = d.id "
    "WHERE d.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL GROUP BY 1"
)
_TRUST = text(
    "SELECT t.trust_level AS level, count(*) AS n FROM document_trust t "
    "JOIN documents d ON d.tenant_id = t.tenant_id AND d.id = t.document_id "
    "WHERE t.tenant_id = nexus_ctx_tenant() AND d.deleted_at IS NULL GROUP BY 1"
)
_AGENTS = text(
    "SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS enabled FROM agents "
    "WHERE tenant_id = nexus_ctx_tenant()"
)
_RUNS = text(
    "SELECT status, count(*) AS n FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() "
    "AND created_at > now() - make_interval(days => :days) GROUP BY status"
)
_APPROVALS = text(
    "SELECT count(*) FROM approval_requests WHERE tenant_id = nexus_ctx_tenant() "
    "AND status = 'pending' AND expires_at > clock_timestamp()"
)
_TOOLS = text(
    "SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS enabled, "
    "count(*) FILTER (WHERE requires_approval) AS requires_approval FROM tools "
    "WHERE tenant_id = nexus_ctx_tenant()"
)
_EVALS = text(
    "SELECT (SELECT count(*) FROM eval_datasets WHERE tenant_id = nexus_ctx_tenant()) AS datasets, "
    "(SELECT summary FROM eval_runs WHERE tenant_id = nexus_ctx_tenant() AND status = 'succeeded' "
    " ORDER BY finished_at DESC LIMIT 1) AS last_summary"
)


def _counts(rows: Any, key: str) -> dict[str, int]:
    return {str(getattr(r, key)): int(r.n) for r in rows}


async def overview(session: AsyncSession) -> dict[str, Any]:
    members = _counts((await session.execute(_MEMBERS)).all(), "role")
    agents = (await session.execute(_AGENTS)).one()
    tools = (await session.execute(_TOOLS)).one()
    evals = (await session.execute(_EVALS)).one()
    settings = await gateway_usage.tenant_settings(session)
    usage_rows = await gateway_usage.summary(session, days=USAGE_DAYS)
    last = evals.last_summary if isinstance(evals.last_summary, dict) else None
    return {
        "members": {"total": sum(members.values()), "by_role": members},
        "documents": {
            "by_status": _counts((await session.execute(_DOCUMENTS)).all(), "status"),
            "by_trust": _counts((await session.execute(_TRUST)).all(), "level"),
        },
        "agents": {
            "total": int(agents.total), "enabled": int(agents.enabled),
            "runs_last_30_days": _counts(
                (await session.execute(_RUNS, {"days": USAGE_DAYS})).all(), "status"
            ),
            "pending_approvals": int((await session.execute(_APPROVALS)).scalar_one()),
        },
        "tools": {"total": int(tools.total), "enabled": int(tools.enabled),
                  "requires_approval": int(tools.requires_approval)},
        "evaluations": {
            "datasets": int(evals.datasets),
            "last_pass_rate": last.get("pass_rate") if last else None,
        },
        "usage_last_30_days": usage_rows,
        "policies": {key: settings.get(key) for key in POLICY_KEYS},
    }  # fmt: skip


def policy_enabled(settings: dict[str, object], key: str) -> bool:
    """A feature switch that is ON unless the workspace set it to exactly ``false``."""
    return settings.get(key) is not False
