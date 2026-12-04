"""Database backstop for authorization invariants (M1 step 6).

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-22

The service layer checks these first and returns clean errors. These triggers make the
invariants hold for every code path, including concurrent requests that a check-then-act service
alone cannot serialize. The actor is the transaction's ``app.user_id`` (``nexus_ctx_user()``).

memberships (BEFORE INSERT OR UPDATE OF role_id, status):
* **No self role change:** an actor can never change the role of their own membership.
* **Authority:** when an actor changes, revokes or creates SOMEONE ELSE's membership, the
  actor's active role must grant ``members:manage``, and both the old and the new role rank must
  be <= the actor's own role rank in that tenant.
  An admin (80) therefore cannot touch owners (100). Self-insert (signup, invitation acceptance)
  and self-leave are exempt from the ceiling but not from the last-owner rule.
* **Last owner:** removing or demoting the last active owner is rejected. Concurrent demotions are
  serialized per tenant with a transaction-scoped advisory lock, so two "last-but-one" demotions
  cannot both succeed.

invitations / api_keys (BEFORE INSERT OR UPDATE OF role_id):
* **Authority:** the actor's active role must grant ``members:manage`` (invitations) or
  ``apikeys:manage`` (API keys), and the assigned role's rank must be <= the actor's rank.

Context without an actor (system/task transactions) skips the actor-based checks but never the
last-owner rule.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATEMENTS = (
    # Rank of the actor's active role in the tenant, but only if that role grants p_permission.
    """
    CREATE FUNCTION public.nexus_actor_rank(p_tenant uuid, p_permission text) RETURNS smallint
    LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $fn$
        SELECT r.rank FROM public.memberships AS m
        JOIN public.roles AS r ON r.id = m.role_id
        JOIN public.role_permissions AS rp ON rp.role_id = r.id AND rp.permission = p_permission
        WHERE m.tenant_id = p_tenant AND m.user_id = public.nexus_ctx_user()
          AND m.status = 'active'
    $fn$
    """,
    """
    CREATE FUNCTION public.nexus_membership_invariants() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
    DECLARE
        actor uuid := public.nexus_ctx_user();
        actor_rank smallint;
        old_rank smallint;
        new_rank smallint;
        remaining integer;
    BEGIN
        IF TG_OP = 'UPDATE'
           AND NEW.role_id IS NOT DISTINCT FROM OLD.role_id
           AND NEW.status IS NOT DISTINCT FROM OLD.status THEN
            RETURN NEW;  -- e.g. last_accessed_at bookkeeping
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
            IF actor IS NOT NULL AND NEW.user_id = actor AND NEW.role_id <> OLD.role_id THEN
                RAISE EXCEPTION 'members cannot change their own role'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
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
    """,
    """
    CREATE FUNCTION public.nexus_assignment_authority() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
    DECLARE
        actor_rank smallint;
        role_rank smallint;
        needed text := TG_ARGV[0];  -- members:manage (invitations) / apikeys:manage (API keys)
    BEGIN
        IF public.nexus_ctx_user() IS NULL THEN
            RETURN NEW;
        END IF;
        actor_rank := public.nexus_actor_rank(NEW.tenant_id, needed);
        IF actor_rank IS NULL THEN
            RAISE EXCEPTION 'actor is not an active member of this tenant with %', needed
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        SELECT rank INTO role_rank FROM public.roles WHERE id = NEW.role_id;
        IF role_rank > actor_rank THEN
            RAISE EXCEPTION 'insufficient authority for this role'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END
    $fn$
    """,
    # Named to fire AFTER trg_memberships_role_tenant (BEFORE triggers run in name order), so a
    # foreign role is still reported as "not available to this tenant".
    "CREATE TRIGGER trg_memberships_zz_invariants BEFORE INSERT OR UPDATE OF role_id, status "
    "ON public.memberships FOR EACH ROW EXECUTE FUNCTION public.nexus_membership_invariants()",
    "CREATE TRIGGER trg_invitations_zz_authority BEFORE INSERT OR UPDATE OF role_id "
    "ON public.invitations FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_assignment_authority('members:manage')",
    "CREATE TRIGGER trg_api_keys_zz_authority BEFORE INSERT OR UPDATE OF role_id "
    "ON public.api_keys FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_assignment_authority('apikeys:manage')",
    # Internal plumbing: not callable by the runtime role directly.
    "REVOKE EXECUTE ON FUNCTION public.nexus_membership_invariants() FROM PUBLIC, nexus_app",
    "REVOKE EXECUTE ON FUNCTION public.nexus_assignment_authority() FROM PUBLIC, nexus_app",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_api_keys_zz_authority ON public.api_keys")
    op.execute("DROP TRIGGER IF EXISTS trg_invitations_zz_authority ON public.invitations")
    op.execute("DROP TRIGGER IF EXISTS trg_memberships_zz_invariants ON public.memberships")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_assignment_authority()")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_membership_invariants()")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_actor_rank(uuid, text)")
