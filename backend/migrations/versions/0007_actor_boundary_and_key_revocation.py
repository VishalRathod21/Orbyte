"""Close the actorless bypass; revoke a removed member's API keys (M1 step 6 closeout).

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-22

Migration 0006 is left untouched; this revision replaces two of its trigger functions in place
(``CREATE OR REPLACE`` keeps the triggers and the REVOKEd privileges) and adds two triggers.
See ADR-0015.

1. **Actorless bypass closed.** In 0006, a transaction with no ``app.user_id`` skipped every
   actor check. That covered system/task contexts and also every API-key principal (an API key's
   database context has no user). The functions now **fail closed** when no user actor is present:

   * memberships: creating, re-roling or removing a membership is rejected;
   * invitations / API keys: assigning a role is rejected.

   The only exception is a role that is a member of the table's owner role (the migration role
   ``nexus_owner``; superusers). Such a role can already ALTER TABLE ... DISABLE TRIGGER, so
   exempting it grants nothing new. The runtime role ``nexus_app`` is never one of them.
   The last-owner rule still applies to every role, the exempt ones included.

2. **Creator-removed API keys (policy, ADR-0015).** When a membership goes from ``active`` to
   ``revoked``, every still-active API key that member created in that tenant is revoked in the
   same statement (``api_keys.created_by`` + the existing composite FK
   ``fk_api_keys_creator (tenant_id, created_by) -> memberships (tenant_id, user_id)``). The
   service revokes and audits these keys explicitly first; this trigger is the backstop for any
   other code path. It runs as the invoking role under RLS. The memberships UPDATE policy already
   requires ``tenant_id = nexus_ctx_tenant()``, so the tenant's keys are always visible to it.

3. **Revocation is final.** Once ``api_keys.revoked_at`` is set, it can't be cleared or changed.
   ``nexus_app`` holds UPDATE on that column, and without this a later code path could
   resurrect a revoked key.

No table, column or grant changes.
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# True only for roles that can already bypass the trigger: members of the table's owner role
# (pg_has_role is always true for superusers). Not SECURITY DEFINER: current_user is the caller.
_TRUSTED_ACTORLESS = """
CREATE FUNCTION public.nexus_actorless_trusted(p_table oid) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $fn$
    SELECT pg_catalog.pg_has_role(
        current_user,
        (SELECT c.relowner FROM pg_catalog.pg_class AS c WHERE c.oid = p_table),
        'MEMBER'
    )
$fn$
"""

_MEMBERSHIP_INVARIANTS = """
CREATE OR REPLACE FUNCTION public.nexus_membership_invariants() RETURNS trigger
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

    -- 0007: no user actor => fail closed, unless the role could disable this trigger anyway.
    IF actor IS NULL AND NOT public.nexus_actorless_trusted(TG_RELID) THEN
        RAISE EXCEPTION 'membership changes require an authenticated user actor'
            USING ERRCODE = 'insufficient_privilege';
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

_ASSIGNMENT_AUTHORITY = """
CREATE OR REPLACE FUNCTION public.nexus_assignment_authority() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    actor_rank smallint;
    role_rank smallint;
    needed text := TG_ARGV[0];  -- members:manage (invitations) / apikeys:manage (API keys)
BEGIN
    IF public.nexus_ctx_user() IS NULL THEN
        -- 0007: fail closed for actorless runtime transactions (incl. API-key principals).
        IF public.nexus_actorless_trusted(TG_RELID) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'assigning a role requires an authenticated user actor with %', needed
            USING ERRCODE = 'insufficient_privilege';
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
"""

_REVOKE_CREATOR_KEYS = """
CREATE FUNCTION public.nexus_revoke_creator_api_keys() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
BEGIN
    UPDATE public.api_keys SET revoked_at = now()
    WHERE tenant_id = NEW.tenant_id AND created_by = NEW.user_id AND revoked_at IS NULL;
    RETURN NULL;
END
$fn$
"""

_REVOCATION_FINAL = """
CREATE FUNCTION public.nexus_api_key_revocation_final() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
BEGIN
    RAISE EXCEPTION 'API key revocation is final'
        USING ERRCODE = 'insufficient_privilege';
END
$fn$
"""

_STATEMENTS = (
    _TRUSTED_ACTORLESS,
    _MEMBERSHIP_INVARIANTS,
    _ASSIGNMENT_AUTHORITY,
    _REVOKE_CREATOR_KEYS,
    _REVOCATION_FINAL,
    "CREATE TRIGGER trg_memberships_revoke_creator_keys AFTER UPDATE OF status "
    "ON public.memberships FOR EACH ROW "
    "WHEN (OLD.status = 'active' AND NEW.status = 'revoked') "
    "EXECUTE FUNCTION public.nexus_revoke_creator_api_keys()",
    "CREATE TRIGGER trg_api_keys_revocation_final BEFORE UPDATE OF revoked_at "
    "ON public.api_keys FOR EACH ROW "
    "WHEN (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at) "
    "EXECUTE FUNCTION public.nexus_api_key_revocation_final()",
    # Internal plumbing: not callable by the runtime role directly.
    "REVOKE EXECUTE ON FUNCTION public.nexus_revoke_creator_api_keys() FROM PUBLIC, nexus_app",
    "REVOKE EXECUTE ON FUNCTION public.nexus_api_key_revocation_final() FROM PUBLIC, nexus_app",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def _restore_0006_functions() -> None:
    """Re-create 0006's exact function bodies (loaded from its file; 0006 is never edited)."""
    path = Path(__file__).with_name("0006_membership_invariants.py")
    spec = importlib.util.spec_from_file_location("_nexus_migration_0006", path)
    if spec is None or spec.loader is None:  # pragma: no cover - file ships with the package
        raise RuntimeError("migration 0006 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    targets = ("public.nexus_membership_invariants()", "public.nexus_assignment_authority()")
    for statement in module._STATEMENTS:
        body = statement.lstrip()
        if body.startswith("CREATE FUNCTION") and any(t in body for t in targets):
            op.execute(body.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_api_keys_revocation_final ON public.api_keys")
    op.execute("DROP TRIGGER IF EXISTS trg_memberships_revoke_creator_keys ON public.memberships")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_api_key_revocation_final()")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_revoke_creator_api_keys()")
    _restore_0006_functions()
    op.execute("DROP FUNCTION IF EXISTS public.nexus_actorless_trusted(oid)")
