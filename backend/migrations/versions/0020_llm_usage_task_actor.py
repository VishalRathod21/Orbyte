"""Usage ledger: a task actor for local, shadow security screening (G3.5 follow-up, Module 3).

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-28

Migrations 0001-0019 are untouched.

Until now every model call belonged to a user or an API key (migration 0012). The shadow judge
(ADR-0040) runs in a tenant task with no user: its calls go through the same gateway and must be
recorded in the same ledger, attributed to what they are. This migration lets a usage row say so:

* ``actor_type`` may be ``task``; such a row has **no user and no API key** and names the
  reviewed purpose it ran under in the new ``purpose`` column (for example
  ``task.security_screening``). User and API-key rows never carry a purpose.
* A task row is always ``external = false``: the database itself refuses to record a task call to
  an external provider, whatever the application did. (The gateway refuses such a call before it
  is made; this is the second layer.)
* The insert policy admits a task row only from a context without a user, for the context's own
  tenant. As for API-key rows since 0012, the database can see that no user is acting but not
  which kind of actorless context it is; which code may open such a context is the application's
  boundary (``SystemPurpose``, ADR-0015).

The table stays append-only (its triggers are untouched); existing rows satisfy the new
constraints unchanged. Downgrade restores the 0012 constraints as ``NOT VALID`` (rows written
meanwhile by tasks stay as history and are not re-checked) and drops the ``purpose`` column, which
loses the purpose of those rows.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"

_UPGRADE = [
    "ALTER TABLE public.llm_usage_events ADD COLUMN purpose text NULL "
    "CONSTRAINT ck_llm_usage_events_purpose CHECK (purpose ~ '^[a-z][a-z0-9_.]{0,63}$')",
    # The 0012 column check was unnamed; PostgreSQL named it <table>_<column>_check.
    "ALTER TABLE public.llm_usage_events DROP CONSTRAINT llm_usage_events_actor_type_check",
    "ALTER TABLE public.llm_usage_events ADD CONSTRAINT ck_llm_usage_events_actor_type "
    "CHECK (actor_type IN ('user', 'api_key', 'task'))",
    "ALTER TABLE public.llm_usage_events DROP CONSTRAINT ck_llm_usage_events_principal",
    "ALTER TABLE public.llm_usage_events ADD CONSTRAINT ck_llm_usage_events_principal CHECK ("
    "(actor_type = 'user' AND user_id IS NOT NULL AND api_key_id IS NULL AND purpose IS NULL) "
    "OR (actor_type = 'api_key' AND api_key_id IS NOT NULL AND user_id IS NULL "
    "AND purpose IS NULL) "
    "OR (actor_type = 'task' AND user_id IS NULL AND api_key_id IS NULL "
    "AND purpose IS NOT NULL AND external = false))",
    "DROP POLICY llm_usage_events_app_insert ON public.llm_usage_events",
    f"""
    CREATE POLICY llm_usage_events_app_insert ON public.llm_usage_events FOR INSERT TO nexus_app
    WITH CHECK (
        tenant_id = {_CTX}
        AND (   (actor_type = 'user' AND user_id = public.nexus_ctx_user())
             OR (actor_type = 'api_key' AND public.nexus_ctx_user() IS NULL)
             OR (actor_type = 'task' AND public.nexus_ctx_user() IS NULL))
    )
    """,
    "GRANT INSERT (purpose) ON public.llm_usage_events TO nexus_app",
]

_DOWNGRADE = [
    "DROP POLICY llm_usage_events_app_insert ON public.llm_usage_events",
    f"""
    CREATE POLICY llm_usage_events_app_insert ON public.llm_usage_events FOR INSERT TO nexus_app
    WITH CHECK (
        tenant_id = {_CTX}
        AND (   (actor_type = 'user' AND user_id = public.nexus_ctx_user())
             OR (actor_type = 'api_key' AND public.nexus_ctx_user() IS NULL))
    )
    """,
    "ALTER TABLE public.llm_usage_events DROP CONSTRAINT ck_llm_usage_events_principal",
    "ALTER TABLE public.llm_usage_events ADD CONSTRAINT ck_llm_usage_events_principal CHECK ("
    "(actor_type = 'user' AND user_id IS NOT NULL AND api_key_id IS NULL) "
    "OR (actor_type = 'api_key' AND api_key_id IS NOT NULL AND user_id IS NULL)) NOT VALID",
    "ALTER TABLE public.llm_usage_events DROP CONSTRAINT ck_llm_usage_events_actor_type",
    "ALTER TABLE public.llm_usage_events ADD CONSTRAINT llm_usage_events_actor_type_check "
    "CHECK (actor_type IN ('user', 'api_key')) NOT VALID",
    "ALTER TABLE public.llm_usage_events DROP COLUMN purpose",
]


def upgrade() -> None:
    for ddl in _UPGRADE:
        op.execute(ddl)


def downgrade() -> None:
    for ddl in _DOWNGRADE:
        op.execute(ddl)
