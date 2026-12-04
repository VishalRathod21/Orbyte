"""Registered tools: a workspace's tools from operator-declared MCP servers (Phase 6).

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-28

Migrations 0001-0023 are untouched. Design: ADR-0045.

**tools.** One row per tool a workspace registered: the server's alias (from the operator's
servers file, never a URL), the tool's name, its description and argument schema as fetched from
the server at registration, and two safety flags. ``read_only`` records that the operator vouched
the tool has no side effects; a tool that is not read-only **must** require approval (a check
constraint), so a side-effecting tool can never be callable without a human decision (Phase 7).
``enabled`` and the description and schema may change (``version`` increases); the identity, the
server, the tool name and the safety flags never change: registering something else is a new row.

Row-level security confines the table to the context's tenant. No role can delete or truncate.
Downgrade drops the table.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TENANT = "public.nexus_ctx_tenant()"

_TOOLS = """
CREATE TABLE public.tools (
    id                 uuid PRIMARY KEY,
    tenant_id          uuid NOT NULL REFERENCES public.tenants (id),
    server_alias       text NOT NULL CHECK (server_alias ~ '^[a-z][a-z0-9-]{0,31}$'),
    tool_name          text NOT NULL CHECK (tool_name ~ '^[A-Za-z0-9_.-]{1,64}$'),
    description        text NOT NULL DEFAULT '' CHECK (char_length(description) <= 2000),
    input_schema       jsonb NOT NULL CHECK (
        jsonb_typeof(input_schema) = 'object' AND octet_length(input_schema::text) <= 20000),
    read_only          boolean NOT NULL,
    requires_approval  boolean NOT NULL DEFAULT false,
    enabled            boolean NOT NULL DEFAULT true,
    version            integer NOT NULL DEFAULT 1 CHECK (version BETWEEN 1 AND 1000000),
    created_by         uuid NOT NULL REFERENCES public.users (id),
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_tools_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT uq_tools_tenant_server_tool UNIQUE (tenant_id, server_alias, tool_name),
    CONSTRAINT ck_tools_side_effects_need_approval CHECK (read_only OR requires_approval)
)
"""

_GUARD = """
CREATE FUNCTION public.nexus_tool_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.version := 1;
        NEW.created_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.created_at;
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.tenant_id, NEW.server_alias, NEW.tool_name, NEW.read_only,
        NEW.requires_approval, NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.server_alias, OLD.tool_name, OLD.read_only,
        OLD.requires_approval, OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION 'tool identity and safety flags are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.version := OLD.version + 1;
    NEW.updated_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_STATEMENTS = [
    "ALTER TABLE public.tools ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE public.tools FORCE ROW LEVEL SECURITY",
    f"CREATE POLICY tools_app_tenant ON public.tools FOR ALL TO nexus_app "
    f"USING (tenant_id = {_TENANT}) WITH CHECK (tenant_id = {_TENANT})",
    "CREATE TRIGGER trg_tools_guard BEFORE INSERT OR UPDATE ON public.tools "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_tool_guard()",
    "CREATE TRIGGER trg_tools_no_truncate BEFORE TRUNCATE ON public.tools "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
    "REVOKE ALL ON public.tools FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_tool_guard() FROM PUBLIC, nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, server_alias, tool_name, description, input_schema, "
    "read_only, requires_approval, created_by) ON public.tools TO nexus_app",
    "GRANT UPDATE (description, input_schema, enabled) ON public.tools TO nexus_app",
]


def upgrade() -> None:
    op.execute(_TOOLS)
    op.execute(_GUARD)
    for ddl in _STATEMENTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE public.tools")
    op.execute("DROP FUNCTION public.nexus_tool_guard()")
