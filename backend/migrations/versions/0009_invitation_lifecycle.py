"""Invitation lifecycle backstop: joining a tenant requires an accepted invitation (M1 step 7).

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-22

Migrations 0001-0008 are left untouched. ``nexus_membership_invariants()`` is replaced in place
(``CREATE OR REPLACE`` keeps its trigger and REVOKEd privileges), and one trigger is added on
``invitations``. See ADR-0017.

Before this revision, any runtime transaction carrying a user actor could *self-insert* a
membership into the context tenant, with any role, and could reinstate its own revoked
membership. The service layer never did that outside signup, but the database didn't connect
self-enrolment to an invitation. Invitation acceptance (step 7) makes this path reachable from a
public endpoint, so the database now enforces it:

1. **Self-enrolment** (an actor creating, or reactivating, an *active* membership for itself) is
   allowed only when:

   * **invitation:** in this same transaction, the actor accepted a pending invitation of this
     tenant for exactly this role (``accepted_by = actor``, ``accepted_at = now()``,
     ``role_id = NEW.role_id``); or
   * **founding owner:** the tenant has no membership rows at all and the role is ``owner``
     (signup, operator bootstrap). Membership rows are never deleted, so this only holds for a
     tenant created in the same transaction.

   Accepting an invitation to a tenant you were removed from reactivates the old row with the
   invited role. That is the one self role change the "no self role change" rule now permits,
   because it is backed by the invitation.

2. **Invitation lifecycle** (``trg_invitations_lifecycle``, BEFORE UPDATE OF accepted_at,
   accepted_by, revoked_at):

   * **final:** an accepted or revoked invitation never changes again (every role);
   * **acceptance:** only by the invited user (``accepted_by = app.user_id``), whose email must
     equal the invitation's email, and only before ``expires_at``. ``accepted_at`` is
     server-assigned;
   * **revocation:** the actor needs ``members:manage`` and a rank at least the invited role's
     rank (an admin can't revoke an owner invitation).

   Actorless runtime transactions fail closed. The migration role (a member of the table's owner
   role, which can disable triggers anyway) is exempt from the actor checks, but finality binds
   every role.

Everything else in 0007's membership rules is unchanged: the manager authority ceiling, no other
self role change, actorless fail-closed, and the last-owner rule for every role.

No table, column, grant or RLS changes.
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEMBERSHIP_INVARIANTS = """
CREATE OR REPLACE FUNCTION public.nexus_membership_invariants() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    actor uuid := public.nexus_ctx_user();
    actor_rank smallint;
    old_rank smallint;
    new_rank smallint;
    remaining integer;
    invited boolean := false;
BEGIN
    IF TG_OP = 'UPDATE'
       AND NEW.role_id IS NOT DISTINCT FROM OLD.role_id
       AND NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NEW;  -- e.g. last_accessed_at bookkeeping
    END IF;

    -- 0007: no user actor => fail closed, unless the role could disable this trigger anyway.
    IF actor IS NULL AND NOT public.nexus_actorless_trusted(TG_RELID) THEN
        RAISE EXCEPTION 'membership changes require an authenticated user actor'
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    -- 0009: self-enrolment (joining, or rejoining, as an active member) needs an invitation
    -- accepted by this actor in this transaction, or must be a brand-new tenant's founding owner.
    IF actor IS NOT NULL AND NEW.user_id = actor AND NEW.status = 'active'
       AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'active') THEN
        invited := EXISTS (
            SELECT 1 FROM public.invitations AS i
            WHERE i.tenant_id = NEW.tenant_id AND i.accepted_by = actor
              AND i.role_id = NEW.role_id AND i.accepted_at = pg_catalog.now()
        );
        IF NOT invited AND NOT (
            TG_OP = 'INSERT'
            AND NEW.role_id = '00000000-0000-7000-8000-000000000101'
            AND NOT EXISTS (
                SELECT 1 FROM public.memberships AS m
                WHERE m.tenant_id = NEW.tenant_id AND m.id <> NEW.id
            )
        ) THEN
            RAISE EXCEPTION 'joining an organization requires an accepted invitation'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;

    IF actor IS NOT NULL AND NEW.user_id <> actor THEN
        actor_rank := public.nexus_actor_rank(NEW.tenant_id, 'members:manage');
        IF actor_rank IS NULL THEN
            RAISE EXCEPTION 'actor is not an active member of this tenant with members:manage'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        SELECT rank INTO new_rank FROM public.roles WHERE id = NEW.role_id;
        IF TG_OP = 'UPDATE' THEN
            SELECT rank INTO old_rank FROM public.roles WHERE id = OLD.role_id;
        END IF;
        IF new_rank > actor_rank OR coalesce(old_rank, 0) > actor_rank THEN
            RAISE EXCEPTION 'insufficient authority for this role'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        -- The only self role change: rejoining through an invitation for that role.
        IF actor IS NOT NULL AND NEW.user_id = actor AND NEW.role_id <> OLD.role_id
           AND NOT invited THEN
            RAISE EXCEPTION 'members cannot change their own role'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        -- Last owner: applies to EVERY role, trusted actorless ones included.
        IF OLD.status = 'active' AND OLD.role_id = '00000000-0000-7000-8000-000000000101'
           AND NOT (NEW.status = 'active'
                    AND NEW.role_id = '00000000-0000-7000-8000-000000000101') THEN
            PERFORM pg_advisory_xact_lock(
                hashtextextended('nexus:owners:' || NEW.tenant_id::text, 0)
            );
            SELECT count(*) INTO remaining FROM public.memberships
            WHERE tenant_id = NEW.tenant_id AND role_id = '00000000-0000-7000-8000-000000000101'
              AND status = 'active' AND id <> NEW.id;
            IF remaining = 0 THEN
                RAISE EXCEPTION 'cannot remove or demote the last owner'
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END
$fn$
"""

_INVITATION_LIFECYCLE = """
CREATE FUNCTION public.nexus_invitation_lifecycle() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    actor uuid := public.nexus_ctx_user();
    actor_rank smallint;
    role_rank smallint;
BEGIN
    -- Final states bind every role, the migration role included.
    IF OLD.accepted_at IS NOT NULL OR OLD.revoked_at IS NOT NULL THEN
        IF NEW.accepted_at IS DISTINCT FROM OLD.accepted_at
           OR NEW.accepted_by IS DISTINCT FROM OLD.accepted_by
           OR NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
            RAISE EXCEPTION 'invitation is no longer pending'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.accepted_at IS NULL AND NEW.accepted_by IS NULL AND NEW.revoked_at IS NULL THEN
        RETURN NEW;
    END IF;

    IF actor IS NULL THEN
        IF public.nexus_actorless_trusted(TG_RELID) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'invitation changes require an authenticated user actor'
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    IF NEW.revoked_at IS NULL THEN
        -- Acceptance: only the invited user, only before expiry; the time is server-assigned.
        IF NEW.accepted_by IS DISTINCT FROM actor THEN
            RAISE EXCEPTION 'an invitation can only be accepted by the invited user'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF OLD.expires_at <= pg_catalog.now() THEN
            RAISE EXCEPTION 'invitation has expired'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM public.users AS u WHERE u.id = actor AND u.email = OLD.email
        ) THEN
            RAISE EXCEPTION 'invitation was issued to a different email address'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.accepted_at := pg_catalog.now();
    ELSE
        -- Revocation: members:manage and authority over the invited role.
        actor_rank := public.nexus_actor_rank(NEW.tenant_id, 'members:manage');
        SELECT rank INTO role_rank FROM public.roles WHERE id = OLD.role_id;
        IF actor_rank IS NULL OR role_rank > actor_rank THEN
            RAISE EXCEPTION 'insufficient authority to revoke this invitation'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    RETURN NEW;
END
$fn$
"""

_STATEMENTS = (
    _MEMBERSHIP_INVARIANTS,
    _INVITATION_LIFECYCLE,
    "CREATE TRIGGER trg_invitations_lifecycle "
    "BEFORE UPDATE OF accepted_at, accepted_by, revoked_at ON public.invitations FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_invitation_lifecycle()",
    # Internal plumbing: not callable by the runtime role directly.
    "REVOKE EXECUTE ON FUNCTION public.nexus_invitation_lifecycle() FROM PUBLIC, nexus_app",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def _restore_0007_membership_function() -> None:
    """Re-create 0007's exact function body (loaded from its file; 0007 is never edited)."""
    path = Path(__file__).with_name("0007_actor_boundary_and_key_revocation.py")
    spec = importlib.util.spec_from_file_location("_nexus_migration_0007", path)
    if spec is None or spec.loader is None:  # pragma: no cover - file ships with the package
        raise RuntimeError("migration 0007 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    op.execute(module._MEMBERSHIP_INVARIANTS)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_invitations_lifecycle ON public.invitations")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_invitation_lifecycle()")
    _restore_0007_membership_function()
