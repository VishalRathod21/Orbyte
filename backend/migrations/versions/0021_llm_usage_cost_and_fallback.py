"""Usage ledger: cost per attempt and the fallback trail (Phase 2, gateway completion).

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-28

Migrations 0001-0020 are untouched. Two nullable columns on ``llm_usage_events``:

* ``cost_nanousd`` (bigint, >= 0): the attempt's cost in nano-US-dollars, computed by the gateway
  from the **provider-reported** token counts and the route's declared prices. NULL means unknown:
  the provider reported no usage, or the route declares no prices. It is never estimated. Local
  routes (Ollama, fake) have a price of zero, so their known cost is 0.
* ``fallback_from`` (text, alias pattern): set when this attempt was made on a configured
  fallback route after the named route failed. The failed route's own attempts are recorded as
  usual. A fallback is therefore always visible in the ledger.

A row whose usage is unavailable cannot claim a cost (constraint). The table stays append-only;
existing rows get NULL in both columns. Downgrade drops both columns and loses that information.
The 0011 money ledger (ADR-0020) is not involved.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UPGRADE = [
    "ALTER TABLE public.llm_usage_events ADD COLUMN cost_nanousd bigint NULL "
    "CONSTRAINT ck_llm_usage_events_cost CHECK (cost_nanousd BETWEEN 0 AND 4000000000000000000)",
    "ALTER TABLE public.llm_usage_events ADD COLUMN fallback_from text NULL "
    "CONSTRAINT ck_llm_usage_events_fallback_from "
    "CHECK (fallback_from ~ '^[a-z][a-z0-9-]{0,63}$')",
    "ALTER TABLE public.llm_usage_events ADD CONSTRAINT ck_llm_usage_events_cost_needs_usage "
    "CHECK (cost_nanousd IS NULL OR usage_source = 'provider_reported')",
    "GRANT INSERT (cost_nanousd, fallback_from) ON public.llm_usage_events TO nexus_app",
]

_DOWNGRADE = [
    "ALTER TABLE public.llm_usage_events DROP CONSTRAINT ck_llm_usage_events_cost_needs_usage",
    "ALTER TABLE public.llm_usage_events DROP COLUMN fallback_from",
    "ALTER TABLE public.llm_usage_events DROP COLUMN cost_nanousd",
]


def upgrade() -> None:
    for ddl in _UPGRADE:
        op.execute(ddl)


def downgrade() -> None:
    for ddl in _DOWNGRADE:
        op.execute(ddl)
