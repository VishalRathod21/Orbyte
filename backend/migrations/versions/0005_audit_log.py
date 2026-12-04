"""Append-only security audit log.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-21

Design: plan §18.8, ADR-0013.

* Tenant-scoped events carry ``tenant_id``. Pre-authentication events (e.g. a failed login for an
  unknown email) have ``tenant_id IS NULL`` and are readable by no tenant.
* ENABLE + FORCE RLS. SELECT: own tenant only. INSERT: either the row's tenant equals the
  transaction's tenant context, or the row is tenant-less AND the transaction has no
  authenticated context. A tenant-scoped transaction therefore cannot write "orphan" events that
  would be hidden from that tenant's administrators.
* nexus_app may only INSERT (without ``created_at``: timestamps are always server-assigned, so
  events cannot be back- or forward-dated) and SELECT. No UPDATE, DELETE or TRUNCATE privilege.
* Append-only triggers reject UPDATE, DELETE and TRUNCATE for every role, including the table owner.
  Changing that requires an explicit, reviewable migration that drops the triggers.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATEMENTS = (
    """
    CREATE FUNCTION public.nexus_audit_log_append_only() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
    BEGIN
        RAISE EXCEPTION 'audit_log is append-only (% rejected)', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END
    $fn$
    """,
    r"""
    CREATE TABLE public.audit_log (
        id             uuid PRIMARY KEY,
        tenant_id      uuid NULL REFERENCES public.tenants (id),
        created_at     timestamptz NOT NULL DEFAULT now(),
        actor_type     text NOT NULL,
        actor_id       uuid NULL,
        session_id     uuid NULL,
        action         text NOT NULL,
        resource_type  text NULL,
        resource_id    text NULL,
        outcome        text NOT NULL,
        request_id     text NULL,
        ip             inet NULL,
        user_agent     text NULL,
        details        jsonb NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT ck_audit_log_actor_type CHECK (
            actor_type IN ('user', 'api_key', 'task', 'operator', 'system', 'anonymous')
        ),
        -- Identified principals must name themselves; anonymous pre-auth events cannot.
        CONSTRAINT ck_audit_log_actor_identity CHECK (
            (actor_type IN ('user', 'api_key', 'operator') AND actor_id IS NOT NULL)
            OR (actor_type = 'anonymous' AND actor_id IS NULL)
            OR actor_type IN ('task', 'system')
        ),
        CONSTRAINT ck_audit_log_action CHECK (
            char_length(action) <= 100 AND action ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$'
        ),
        CONSTRAINT ck_audit_log_outcome CHECK (outcome IN ('success', 'failure', 'denied')),
        CONSTRAINT ck_audit_log_resource_type
            CHECK (resource_type IS NULL OR resource_type ~ '^[a-z][a-z0-9_]{0,63}$'),
        CONSTRAINT ck_audit_log_resource_id
            CHECK (resource_id IS NULL OR char_length(resource_id) BETWEEN 1 AND 128),
        -- Same charset as the X-Request-ID middleware: no control characters (log injection).
        CONSTRAINT ck_audit_log_request_id
            CHECK (request_id IS NULL OR request_id ~ '^[A-Za-z0-9._-]{1,128}$'),
        CONSTRAINT ck_audit_log_user_agent
            CHECK (user_agent IS NULL OR char_length(user_agent) <= 512),
        CONSTRAINT ck_audit_log_details CHECK (
            jsonb_typeof(details) = 'object' AND octet_length(details::text) <= 8192
        )
    )
    """,
    # Query paths: tenant timeline, per-action and per-actor filters, request correlation, and
    # tenant-less (pre-auth) events for future platform tooling.
    "CREATE INDEX ix_audit_log_tenant_created ON public.audit_log (tenant_id, created_at DESC)",
    "CREATE INDEX ix_audit_log_tenant_action_created "
    "ON public.audit_log (tenant_id, action, created_at DESC)",
    "CREATE INDEX ix_audit_log_tenant_actor_created "
    "ON public.audit_log (tenant_id, actor_id, created_at DESC) WHERE actor_id IS NOT NULL",
    "CREATE INDEX ix_audit_log_request_id "
    "ON public.audit_log (request_id) WHERE request_id IS NOT NULL",
    "CREATE INDEX ix_audit_log_preauth_created "
    "ON public.audit_log (created_at DESC) WHERE tenant_id IS NULL",
    # Append-only for every role (row and statement level).
    "CREATE TRIGGER trg_audit_log_no_update_delete BEFORE UPDATE OR DELETE ON public.audit_log "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_audit_log_append_only()",
    "CREATE TRIGGER trg_audit_log_no_truncate BEFORE TRUNCATE ON public.audit_log "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_audit_log_append_only()",
    # Row-level security.
    "ALTER TABLE public.audit_log ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE public.audit_log FORCE ROW LEVEL SECURITY",
    "CREATE POLICY audit_log_select ON public.audit_log FOR SELECT "
    "USING (tenant_id = nexus_ctx_tenant())",
    """
    CREATE POLICY audit_log_insert ON public.audit_log FOR INSERT WITH CHECK (
        (tenant_id IS NOT NULL AND tenant_id = nexus_ctx_tenant())
        OR (tenant_id IS NULL AND nexus_preauth_active())
    )
    """,
    # Least privilege: replace default table-wide DML with SELECT + column-level INSERT.
    "REVOKE ALL ON public.audit_log FROM nexus_app, PUBLIC",
    "GRANT SELECT ON public.audit_log TO nexus_app",
    "GRANT INSERT (id, tenant_id, actor_type, actor_id, session_id, action, resource_type, "
    "resource_id, outcome, request_id, ip, user_agent, details) "
    "ON public.audit_log TO nexus_app",
    # Trigger function is internal plumbing: nobody needs to call it directly.
    "REVOKE EXECUTE ON FUNCTION public.nexus_audit_log_append_only() FROM PUBLIC, nexus_app",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.audit_log")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_audit_log_append_only()")
