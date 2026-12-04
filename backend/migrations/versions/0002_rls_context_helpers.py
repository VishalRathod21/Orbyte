"""RLS context helper functions (tenant context + pre-auth capability settings).

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-21

Design: plan §18.2-18.5, ADR-0011. All functions are SQL, STABLE, SECURITY INVOKER and
fully schema-qualified (pg_catalog.*) so RLS policies can inline them. Every helper returns NULL
for unset, empty or malformed input, so a missing or bogus context yields zero rows instead of
data or an error. ``nexus_app`` cannot create objects in ``public``, so these cannot be shadowed.

    nexus_ctx_uuid(setting)      -> uuid   strict UUID parse of a setting, else NULL
    nexus_ctx_tenant()           -> uuid   app.tenant_id
    nexus_ctx_user()             -> uuid   app.user_id
    nexus_preauth_active()       -> bool   true only if app.tenant_id AND app.user_id are unset
    nexus_preauth_text(name)     -> text   app.preauth_<name>, trimmed, <= 320 chars, if pre-auth
    nexus_preauth_uuid(name)     -> uuid   strict UUID variant
    nexus_preauth_sha256(name)   -> bytea  64 lowercase hex chars decoded, else NULL
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FUNCTIONS = [
    """
    CREATE FUNCTION public.nexus_ctx_uuid(setting_name text) RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT CASE WHEN v ~* '^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$' THEN v::uuid END
        FROM (SELECT pg_catalog.current_setting(setting_name, true) AS v) AS s
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_ctx_tenant() RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT public.nexus_ctx_uuid('app.tenant_id')
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_ctx_user() RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT public.nexus_ctx_uuid('app.user_id')
    $fn$
    """,
    # Pre-auth clauses are inert as soon as ANY authenticated context value is present, even a
    # malformed one (raw-setting check), so they can never widen a tenant query.
    """
    CREATE FUNCTION public.nexus_preauth_active() RETURNS boolean
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT coalesce(pg_catalog.current_setting('app.tenant_id', true), '') = ''
           AND coalesce(pg_catalog.current_setting('app.user_id', true), '') = ''
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_preauth_text(name text) RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT CASE
                 WHEN public.nexus_preauth_active() AND v <> '' AND pg_catalog.length(v) <= 320
                 THEN v
               END
        FROM (
            SELECT pg_catalog.btrim(
                       coalesce(pg_catalog.current_setting('app.preauth_' || name, true), '')
                   ) AS v
        ) AS s
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_preauth_uuid(name text) RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT CASE WHEN v ~* '^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$' THEN v::uuid END
        FROM (SELECT public.nexus_preauth_text(name) AS v) AS s
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_preauth_sha256(name text) RETURNS bytea
    LANGUAGE sql STABLE PARALLEL SAFE AS $fn$
        SELECT CASE WHEN v ~ '^[0-9a-f]{64}$' THEN pg_catalog.decode(v, 'hex') END
        FROM (SELECT public.nexus_preauth_text(name) AS v) AS s
    $fn$
    """,
]

_DROP_ORDER = [
    "nexus_preauth_sha256(text)",
    "nexus_preauth_uuid(text)",
    "nexus_preauth_text(text)",
    "nexus_preauth_active()",
    "nexus_ctx_user()",
    "nexus_ctx_tenant()",
    "nexus_ctx_uuid(text)",
]


def upgrade() -> None:
    for ddl in _FUNCTIONS:
        op.execute(ddl)
    # Explicit grants (default privileges also cover this; be explicit for auditability).
    for signature in _DROP_ORDER:
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO nexus_app")


def downgrade() -> None:
    for signature in _DROP_ORDER:
        op.execute(f"DROP FUNCTION IF EXISTS public.{signature}")
