"""Make auth-session revocation irreversible (M1 pre-step-7 hardening).

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-22

Migrations 0001-0007 are left untouched. This applies ADR-0015's "revocation is final" rule
(already enforced for API keys by 0007) to ``auth_sessions``. See ADR-0016.

``nexus_app`` holds UPDATE on ``auth_sessions (last_used_at, revoked_at, revoked_reason)``. Without
this trigger, any runtime code path could reinstate a revoked session by clearing both columns
together (0003's ``ck_auth_sessions_revocation`` only requires the two to be NULL together).

``trg_auth_sessions_revocation_final`` is BEFORE UPDATE OF revoked_at, revoked_reason, and fires
only for rows that are already revoked:

* **Reactivation is rejected** (SQLSTATE 42501): setting ``revoked_at`` or ``revoked_reason`` to
  NULL.
* **Repeated revocation is a safe no-op:** a new timestamp or reason is discarded. The original
  ``revoked_at`` and ``revoked_reason`` are kept, so the forensic record of when and why the session
  ended can't be rewritten. Today every runtime revocation filters on ``revoked_at IS NULL``. This
  makes an unfiltered future revocation idempotent instead of an error.
* Revoking an active session (NULL -> timestamp), reading revoked sessions, auditing them, and
  ``last_used_at`` bookkeeping are unaffected.

**Migration-owner behavior (explicit):** like the last-owner rule and API-key finality, this is an
*invariant*, not an actor check, so it binds every role, the migration role and superusers
included. The trusted-migration-role exemption from 0007 covers actor checks only. A deliberate
reversal needs DDL (``ALTER TABLE ... DISABLE TRIGGER``) in a reviewed migration.

No table, column, grant or RLS changes.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FUNCTION = """
CREATE FUNCTION public.nexus_session_revocation_final() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
BEGIN
    IF NEW.revoked_at IS NULL OR NEW.revoked_reason IS NULL THEN
        RAISE EXCEPTION 'session revocation is final'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Re-revocation: keep the original record of when and why the session ended.
    NEW.revoked_at := OLD.revoked_at;
    NEW.revoked_reason := OLD.revoked_reason;
    RETURN NEW;
END
$fn$
"""

_STATEMENTS = (
    _FUNCTION,
    "CREATE TRIGGER trg_auth_sessions_revocation_final "
    "BEFORE UPDATE OF revoked_at, revoked_reason ON public.auth_sessions FOR EACH ROW "
    "WHEN (OLD.revoked_at IS NOT NULL) "
    "EXECUTE FUNCTION public.nexus_session_revocation_final()",
    # Internal plumbing: not callable by the runtime role directly.
    "REVOKE EXECUTE ON FUNCTION public.nexus_session_revocation_final() FROM PUBLIC, nexus_app",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_auth_sessions_revocation_final ON public.auth_sessions")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_session_revocation_final()")
