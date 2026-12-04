"""Usage events: one append-only row per provider attempt (migration 0012, ADR-0024).

Written and read only inside a session scoped to the caller's tenant context, and every query also
filters ``tenant_id = nexus_ctx_tenant()`` explicitly on top of row-level security (ADR-0011).
A row has no column for prompt text, response text or credentials.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import text

from nexus.core.orm import new_uuid7
from nexus.core.tenancy import AsyncSession

_INSERT = text(
    "INSERT INTO llm_usage_events (id, tenant_id, request_id, attempt_no, actor_type, user_id, "
    "api_key_id, model_alias, provider, provider_model, external, status, error_class, "
    "http_status, usage_source, input_tokens, output_tokens, finish_reason, max_output_tokens, "
    "latency_ms, provider_request_id, purpose, cost_nanousd, fallback_from) VALUES (:id, "
    ":tenant_id, :request_id, :attempt_no, "
    ":actor_type, :user_id, :api_key_id, :model_alias, :provider, :provider_model, :external, "
    ":status, :error_class, :http_status, :usage_source, :input_tokens, :output_tokens, "
    ":finish_reason, :max_output_tokens, :latency_ms, :provider_request_id, :purpose, "
    ":cost_nanousd, :fallback_from)"
)
_EXTERNAL_INFERENCE = text("SELECT settings FROM tenants WHERE id = nexus_ctx_tenant()")


@dataclass(frozen=True, slots=True)
class UsageEvent:
    tenant_id: uuid.UUID
    request_id: str
    attempt_no: int
    actor_type: str
    user_id: uuid.UUID | None
    api_key_id: uuid.UUID | None
    model_alias: str
    provider: str
    provider_model: str
    external: bool
    status: str  # succeeded | failed | not_sent
    error_class: str | None
    http_status: int | None
    input_tokens: int | None
    output_tokens: int | None
    finish_reason: str | None
    max_output_tokens: int
    latency_ms: int
    provider_request_id: str | None
    # Migration 0020: the reviewed purpose of a task actor's call; None for users and API keys.
    purpose: str | None = None
    # Migration 0021: cost from provider-reported tokens and the route's declared prices (None =
    # unknown, never estimated), and the route that failed before a fallback attempt.
    cost_nanousd: int | None = None
    fallback_from: str | None = None


async def record(session: AsyncSession, event: UsageEvent) -> uuid.UUID:
    event_id = new_uuid7()
    reported = event.input_tokens is not None and event.output_tokens is not None
    await session.execute(
        _INSERT,
        {
            **asdict(event),
            "id": event_id,
            "usage_source": "provider_reported" if reported else "unavailable",
        },
    )
    return event_id


async def tenant_settings(session: AsyncSession) -> dict[str, object]:
    """The caller's own tenant settings (RLS: no other tenant's row is visible)."""
    value = (await session.execute(_EXTERNAL_INFERENCE)).scalar_one_or_none()
    return dict(value) if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------- reporting (Phase 2)

# The caller's own workspace only (RLS, plus the explicit filter), grouped by UTC day, model alias
# and actor type. Attempts are counted, so a retried or fallen-back request appears once per
# attempt. Costs are summed over rows that have one; rows without a cost are counted separately,
# so a partial total is never presented as complete.
_SUMMARY = text(
    "SELECT (created_at AT TIME ZONE 'UTC')::date AS day, model_alias, actor_type, "
    "count(*) AS attempts, count(*) FILTER (WHERE status = 'succeeded') AS succeeded, "
    "count(*) FILTER (WHERE status <> 'succeeded') AS failed, "
    "count(*) FILTER (WHERE fallback_from IS NOT NULL) AS fallback_attempts, "
    "COALESCE(sum(input_tokens), 0) AS input_tokens, "
    "COALESCE(sum(output_tokens), 0) AS output_tokens, "
    "count(*) FILTER (WHERE usage_source = 'unavailable' AND status = 'succeeded') "
    "AS succeeded_without_usage, "
    "COALESCE(sum(cost_nanousd), 0) AS cost_nanousd, "
    "count(*) FILTER (WHERE cost_nanousd IS NULL AND status = 'succeeded') "
    "AS succeeded_without_cost "
    "FROM llm_usage_events WHERE tenant_id = nexus_ctx_tenant() "
    "AND created_at >= (now() AT TIME ZONE 'UTC')::date - CAST(:days AS integer) + 1 "
    "GROUP BY 1, 2, 3 ORDER BY 1 DESC, 2, 3"
)


async def summary(session: AsyncSession, *, days: int) -> list[dict[str, object]]:
    """Per day, model alias and actor type, for the last ``days`` UTC days (today included)."""
    result = await session.execute(_SUMMARY, {"days": days})
    return [dict(row) for row in result.mappings().all()]
