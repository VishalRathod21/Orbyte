"""The outcome of an approved tool call (Milestone 2.2).

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-30

Migrations 0001-0026 are untouched. Design: ADR-0046 amendment (Milestone 2.2).

An approved call is claimed (``executed = true``) in its own transaction **before** it is sent, so
it is sent at most once. Until now nothing recorded what happened next: if the worker died after
the claim, a later executor could only say "already executed" and the run recorded a refusal,
although the call may have run. Three columns record the outcome once it is known:

* ``outcome``: ``succeeded`` (the tool returned a result), ``failed`` (the tool returned an
  error), ``refused`` (confirmed not executed: nothing was sent, or the server refused the
  request), ``unknown`` (the call may or may not have run and Nexus cannot tell);
* ``outcome_result``: the screened, bounded result text the model was shown, kept only until the
  run finishes, so a run interrupted after the call can continue with the real result instead of
  sending the call again (cleared like the run's checkpoint);
* ``outcome_at``: set by the trigger.

Only a claimed call has an outcome. A recorded outcome is final, except that ``unknown`` may become
``succeeded`` or ``failed`` when the truth arrives later (an overlapping executor that did send the
call, or a reconciled idempotent call). Nothing else changes; the result can only be cleared.
Downgrade restores the 0025 guard and drops the columns.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = """
ALTER TABLE public.approval_requests
    ADD COLUMN outcome text NULL
        CHECK (outcome IS NULL OR outcome IN ('succeeded', 'failed', 'refused', 'unknown')),
    ADD COLUMN outcome_result text NULL CHECK (
        outcome_result IS NULL OR char_length(outcome_result) <= 6000),
    ADD COLUMN outcome_at timestamptz NULL,
    ADD CONSTRAINT ck_approval_requests_outcome_executed CHECK (outcome IS NULL OR executed),
    ADD CONSTRAINT ck_approval_requests_outcome_result CHECK (
        outcome_result IS NULL OR outcome IN ('succeeded', 'failed')),
    ADD CONSTRAINT ck_approval_requests_outcome_at CHECK ((outcome IS NULL) = (outcome_at IS NULL))
"""

# The 0025 guard with the outcome rules added (marked 0027); everything else is unchanged.
_GUARD = """
CREATE OR REPLACE FUNCTION public.nexus_approval_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'pending' OR NEW.decided_by IS NOT NULL OR NEW.executed THEN
            RAISE EXCEPTION 'an approval request starts pending' USING ERRCODE = 'check_violation';
        END IF;
        -- 0027: a new request has no outcome
        IF NEW.outcome IS NOT NULL OR NEW.outcome_result IS NOT NULL
           OR NEW.outcome_at IS NOT NULL THEN
            RAISE EXCEPTION 'a new request has no outcome' USING ERRCODE = 'check_violation';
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
    -- 0027: the outcome is recorded once (unknown may later become succeeded or failed); the
    -- result is recorded with its outcome and can only be cleared afterwards.
    IF NEW.outcome IS DISTINCT FROM OLD.outcome THEN
        IF NEW.outcome IS NULL OR (OLD.outcome IS NOT NULL AND NOT (
               OLD.outcome = 'unknown' AND NEW.outcome IN ('succeeded', 'failed'))) THEN
            RAISE EXCEPTION 'a recorded outcome is final' USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.outcome_at := pg_catalog.clock_timestamp();
    ELSE
        IF NEW.outcome_at IS DISTINCT FROM OLD.outcome_at THEN
            RAISE EXCEPTION 'the outcome time is set by the database'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.outcome_result IS NOT NULL
           AND NEW.outcome_result IS DISTINCT FROM OLD.outcome_result THEN
            RAISE EXCEPTION 'a result is recorded with its outcome'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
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

# The 0025 guard, verbatim, for downgrade.
_GUARD_0025 = """
CREATE OR REPLACE FUNCTION public.nexus_approval_guard() RETURNS trigger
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

_GRANT = "GRANT UPDATE (outcome, outcome_result) ON public.approval_requests TO nexus_app"
_REVOKE = "REVOKE UPDATE (outcome, outcome_result) ON public.approval_requests FROM nexus_app"


def upgrade() -> None:
    op.execute(_COLUMNS)
    op.execute(_GUARD)
    op.execute("REVOKE ALL ON FUNCTION public.nexus_approval_guard() FROM PUBLIC, nexus_app")
    op.execute(_GRANT)


def downgrade() -> None:
    op.execute(_REVOKE)
    op.execute(_GUARD_0025)
    op.execute("REVOKE ALL ON FUNCTION public.nexus_approval_guard() FROM PUBLIC, nexus_app")
    op.execute(
        "ALTER TABLE public.approval_requests DROP CONSTRAINT ck_approval_requests_outcome_at, "
        "DROP CONSTRAINT ck_approval_requests_outcome_result, "
        "DROP CONSTRAINT ck_approval_requests_outcome_executed, "
        "DROP COLUMN outcome_at, DROP COLUMN outcome_result, DROP COLUMN outcome"
    )
