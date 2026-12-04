"""Invitation acceptance requires proof of the invitation token (M1 step 7 security review).

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-22

Migrations 0001-0009 are left untouched. ``nexus_invitation_lifecycle()`` (0009) is replaced in
place; ``CREATE OR REPLACE`` keeps its trigger and the REVOKEd EXECUTE privilege. See ADR-0017
(review addendum).

**Gap found in review.** 0009 accepted an invitation whenever the transaction's actor
(``app.user_id``) was the invited user. ``app.user_id`` is a transaction-local setting that
application code chooses when it opens a ``TenantContext``. So any code path that opened a context
*claiming* to be the invitee could accept a pending invitation, and then self-enrol through 0009,
without ever presenting the token. The legitimate flow (token, then password) was bypassable.

**Fix: proof of possession, checked by PostgreSQL.** Acceptance now also requires the raw token in
the transaction-local setting ``app.invitation_token``. The trigger checks
``sha256(token) = token_hash`` for exactly the row being accepted, then clears the setting.

* The database stores only the hash. Nothing readable by ``nexus_app`` (rows, settings, logs)
  yields a token, so the capability can't be manufactured from database state. Possession of
  the secret that was handed to the invitee is the only way through.
* The setting is user-settable, but only a value whose hash matches this invitation's
  ``token_hash`` passes. A wrong, empty or missing value is rejected (42501).
* All of 0009 is unchanged: the actor is the invited user, the email matches, the invitation is
  pending and unexpired, ``accepted_at`` is server-assigned, accepted/revoked is final for every
  role, and revocation needs authority. 0009's membership rule still requires this acceptance, in
  the same transaction and for exactly the invited role.
* As before, the migration role is exempt from actor checks only (it can disable triggers
  anyway).

No table, column, grant or RLS changes.
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INVITATION_LIFECYCLE = """
CREATE OR REPLACE FUNCTION public.nexus_invitation_lifecycle() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
DECLARE
    actor uuid := public.nexus_ctx_user();
    actor_rank smallint;
    role_rank smallint;
    presented text;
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
        -- 0010: proof of possession. Only the holder of the raw token passes; it isn't stored.
        presented := coalesce(pg_catalog.current_setting('app.invitation_token', true), '');
        IF presented = ''
           OR pg_catalog.sha256(pg_catalog.convert_to(presented, 'UTF8')) <> OLD.token_hash THEN
            RAISE EXCEPTION 'invitation token required'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        PERFORM pg_catalog.set_config('app.invitation_token', '', true);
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


def upgrade() -> None:
    op.execute(_INVITATION_LIFECYCLE)


def downgrade() -> None:
    """Restore 0009's exact function body (loaded from its file; 0009 is never edited)."""
    path = Path(__file__).with_name("0009_invitation_lifecycle.py")
    spec = importlib.util.spec_from_file_location("_nexus_migration_0009", path)
    if spec is None or spec.loader is None:  # pragma: no cover - file ships with the package
        raise RuntimeError("migration 0009 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    body = module._INVITATION_LIFECYCLE.lstrip()
    op.execute(body.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
