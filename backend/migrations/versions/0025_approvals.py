"""Approval requests: a human decides each call of a tool with side effects (Phase 7).

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-28

Migrations 0001-0024 are untouched. Design: ADR-0046.

**approval_requests.** When an agent run wants to call a tool that requires approval, the run
pauses (``awaiting_approval``) and one row records exactly what would be executed: the tool, its
arguments and their SHA-256. A member with ``approvals:decide`` approves or rejects it. The
lifecycle is enforced by a trigger:

    pending -> approved | rejected | expired | cancelled

A decided request never changes again, except that the stored arguments are cleared once the
call has been executed or the request ended (``arguments`` -> NULL; the hash stays as evidence).
An approval or rejection records who decided and when; the decider can never be the person who
started the run (separation of duties, checked by the trigger). At most one pending request per
run. Row-level security confines the table to the tenant; no role can delete or truncate.
Downgrade drops the table.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TENANT = "public.nexus_ctx_tenant()"

_TABLE = """
CREATE TABLE public.approval_requests (
    id                uuid PRIMARY KEY,
    tenant_id         uuid NOT NULL,
    run_id            uuid NOT NULL,
    tool_id           uuid NOT NULL,
    tool_name         text NOT NULL CHECK (tool_name ~ '^[a-z0-9_]{1,64}$'),
    arguments         jsonb NULL CHECK (
        arguments IS NULL OR (jsonb_typeof(arguments) = 'object'
                              AND octet_length(arguments::text) <= 20000)),
    arguments_sha256  text NOT NULL CHECK (arguments_sha256 ~ '^[0-9a-f]{64}$'),
    status            text NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'approved', 'rejected', 'expired', 'cancelled')),
    requested_by      uuid NOT NULL REFERENCES public.users (id),
    requested_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at        timestamptz NOT NULL,
    decided_by        uuid NULL REFERENCES public.users (id),
    decided_at        timestamptz NULL,
    note              text NULL CHECK (note IS NULL OR char_length(note) <= 1000),
    executed          boolean NOT NULL DEFAULT false,
    CONSTRAINT uq_approval_requests_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT fk_approval_requests_run FOREIGN KEY (tenant_id, run_id)
        REFERENCES public.agent_runs (tenant_id, id),
    CONSTRAINT fk_approval_requests_tool FOREIGN KEY (tenant_id, tool_id)
        REFERENCES public.tools (tenant_id, id),
    CONSTRAINT ck_approval_requests_decision CHECK (
        (status IN ('approved', 'rejected')) = (decided_by IS NOT NULL AND decided_at IS NOT NULL)),
    CONSTRAINT ck_approval_requests_executed CHECK (NOT executed OR status = 'approved')
)
"""

_INDEXES = [
    "CREATE UNIQUE INDEX uq_approval_requests_one_pending ON public.approval_requests (run_id) "
    "WHERE status = 'pending'",
    "CREATE INDEX ix_approval_requests_pending ON public.approval_requests "
    "(tenant_id, requested_at) WHERE status = 'pending'",
]

_GUARD = """
CREATE FUNCTION public.nexus_approval_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'pending' OR NEW.decided_by IS NOT NULL OR NEW.executed THEN
            RAISE EXCEPTION 'an approval request starts pending' USING ERRCODE = 'check_violation';
        END IF;
        NEW.requested_at := pg_catalog.clock_timestamp();
        IF NEW.expires_at <= NEW.requested_at THEN
            RAISE EXCEPTION 'expiry must be in the future' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.tenant_id, NEW.run_id, NEW.tool_id, NEW.tool_name, NEW.arguments_sha256,
        NEW.requested_by, NEW.requested_at, NEW.expires_at)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.run_id, OLD.tool_id, OLD.tool_name, OLD.arguments_sha256,
        OLD.requested_by, OLD.requested_at, OLD.expires_at) THEN
        RAISE EXCEPTION 'approval request identity is immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.arguments IS NOT NULL AND NEW.arguments IS DISTINCT FROM OLD.arguments THEN
        RAISE EXCEPTION 'arguments can only be cleared' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status <> 'pending' THEN
        -- Decided: only clearing the arguments and marking an approved call executed.
        IF (NEW.status, NEW.decided_by, NEW.decided_at, NEW.note)
           IS DISTINCT FROM (OLD.status, OLD.decided_by, OLD.decided_at, OLD.note)
           OR (OLD.executed AND NOT NEW.executed) THEN
            RAISE EXCEPTION 'a decided approval request cannot change'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.status = 'pending' THEN
        IF NEW.decided_by IS NOT NULL OR NEW.executed THEN
            RAISE EXCEPTION 'a pending request has no decision' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.status IN ('approved', 'rejected') THEN
        IF NEW.decided_by IS NULL OR NEW.decided_by IS DISTINCT FROM public.nexus_ctx_user() THEN
            RAISE EXCEPTION 'a decision is recorded by the deciding user'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.decided_by = OLD.requested_by THEN
            RAISE EXCEPTION 'the person who started the run cannot decide its approvals'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.decided_at := pg_catalog.clock_timestamp();
    ELSIF NEW.decided_by IS NOT NULL THEN
        RAISE EXCEPTION 'only approvals and rejections have a decider'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.executed THEN
        RAISE EXCEPTION 'a call is executed after its approval, not with it'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""

_STATEMENTS = [
    "ALTER TABLE public.approval_requests ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE public.approval_requests FORCE ROW LEVEL SECURITY",
    f"CREATE POLICY approval_requests_app_tenant ON public.approval_requests FOR ALL TO nexus_app "
    f"USING (tenant_id = {_TENANT}) WITH CHECK (tenant_id = {_TENANT})",
    "CREATE TRIGGER trg_approval_requests_guard BEFORE INSERT OR UPDATE "
    "ON public.approval_requests FOR EACH ROW EXECUTE FUNCTION public.nexus_approval_guard()",
    "CREATE TRIGGER trg_approval_requests_no_truncate BEFORE TRUNCATE ON public.approval_requests "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
    "REVOKE ALL ON public.approval_requests FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_approval_guard() FROM PUBLIC, nexus_app",
    "GRANT SELECT, INSERT (id, tenant_id, run_id, tool_id, tool_name, arguments, "
    "arguments_sha256, requested_by, expires_at) ON public.approval_requests TO nexus_app",
    "GRANT UPDATE (status, decided_by, note, arguments, executed) "
    "ON public.approval_requests TO nexus_app",
]


def upgrade() -> None:
    op.execute(_TABLE)
    for ddl in _INDEXES:
        op.execute(ddl)
    op.execute(_GUARD)
    for ddl in _STATEMENTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE public.approval_requests")
    op.execute("DROP FUNCTION public.nexus_approval_guard()")
