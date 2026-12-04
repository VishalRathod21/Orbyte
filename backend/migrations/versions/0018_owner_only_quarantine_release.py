"""Owner-only approval of a quarantined document (trust matrix row T18).

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-28

Migrations 0001-0017 are untouched (0018 replaces the trust guard function by ``CREATE OR
REPLACE``; the 0015 and 0017 files themselves are unchanged).

The G3.5 trust matrix says that only an owner may approve a quarantined document (T18). Until now
the service and this guard accepted any user who could reach the review route (owners and admins).
The guard now refuses a user update quarantined -> approved unless the acting user
(``nexus_ctx_user()``) has an **active membership with the system owner role** in the row's
workspace. Everything else in the guard is byte-for-byte the 0017 function:

* the first screening's columns stay immutable;
* a system (no-user) update may still only tighten trust and must name its re-screen record;
* every other review transition is unchanged (flagged -> approved stays open to admins).

The check reads ``memberships`` as the invoking role, under the same row-level security as every
other statement of the transaction; no new privilege is granted. A direct ``UPDATE`` by the
application role with an admin's user context is refused here even if the service check were
bypassed. As for every reviewer rule since 0015, the database trusts ``app.user_id`` as set by
the application's transaction; a session able to forge that setting is outside this boundary.

Downgrade restores the 0017 function. Approvals made by owners remain valid under the older rule.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUARD = """
CREATE OR REPLACE FUNCTION public.nexus_document_trust_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
DECLARE
    doc_deleted boolean;
    acting_user uuid := public.nexus_ctx_user();
BEGIN
    IF TG_RELID <> 'public.document_trust'::regclass OR TG_OP NOT IN ('INSERT', 'UPDATE')
       OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT d.deleted_at IS NOT NULL INTO doc_deleted FROM public.documents d
     WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.document_id;
    IF doc_deleted IS NULL THEN
        RAISE EXCEPTION 'document not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF doc_deleted THEN
        RAISE EXCEPTION 'document is deleted and its trust can no longer change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'INSERT' THEN
        -- Only a screening result is inserted: never a review decision.
        IF NEW.trust_level NOT IN ('clean', 'flagged') OR NEW.reviewed_by_type IS NOT NULL
           OR NEW.reviewed_by_user_id IS NOT NULL OR NEW.reviewed_at IS NOT NULL
           OR NEW.review_required OR NEW.rescreened_at IS NOT NULL THEN
            RAISE EXCEPTION 'trust starts as a screening result' USING ERRCODE = 'check_violation';
        END IF;
        NEW.screened_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.screened_at;
        RETURN NEW;
    END IF;
    IF (NEW.document_id, NEW.tenant_id, NEW.screening_version, NEW.screened_by,
        NEW.instruction_findings, NEW.flagged_chunks, NEW.superseded, NEW.screened_at,
        NEW.flagged_chunk_indexes)
       IS DISTINCT FROM
       (OLD.document_id, OLD.tenant_id, OLD.screening_version, OLD.screened_by,
        OLD.instruction_findings, OLD.flagged_chunks, OLD.superseded, OLD.screened_at,
        OLD.flagged_chunk_indexes) THEN
        RAISE EXCEPTION 'screening results are immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;

    IF acting_user IS NULL THEN
        -- A system re-screen: stricter or unchanged, never looser, never a review.
        IF (NEW.reviewed_by_type, NEW.reviewed_by_user_id, NEW.reviewed_at)
           IS DISTINCT FROM (OLD.reviewed_by_type, OLD.reviewed_by_user_id, OLD.reviewed_at) THEN
            RAISE EXCEPTION 'only a reviewer changes review columns'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.basis_history_id IS NULL
           OR NEW.basis_history_id IS NOT DISTINCT FROM OLD.basis_history_id
           OR NOT EXISTS (
               SELECT 1 FROM public.document_screening_history h
                WHERE h.tenant_id = NEW.tenant_id AND h.id = NEW.basis_history_id
                  AND h.document_id = NEW.document_id AND h.screened_by = 'rescreen'
                  AND h.trust_after = NEW.trust_level
                  AND h.review_required_after = NEW.review_required) THEN
            RAISE EXCEPTION 'a system update names the new re-screen record it is based on'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NOT (
            (OLD.trust_level = 'clean' AND NEW.trust_level = 'flagged' AND NOT NEW.review_required)
            OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'approved'
                AND NEW.review_required AND NOT OLD.review_required)
        ) THEN
            RAISE EXCEPTION 'invalid re-screen transition % -> %', OLD.trust_level, NEW.trust_level
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.rescreened_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.rescreened_at;
        RETURN NEW;
    END IF;

    -- A review by a user: the re-screen basis is not the reviewer's to change.
    IF (NEW.basis_history_id, NEW.rescreened_at)
       IS DISTINCT FROM (OLD.basis_history_id, OLD.rescreened_at) THEN
        RAISE EXCEPTION 'screening results are immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT (
        (OLD.trust_level = 'clean' AND NEW.trust_level = 'quarantined')
        OR (OLD.trust_level = 'flagged' AND NEW.trust_level IN ('approved', 'quarantined'))
        OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'quarantined')
        OR (OLD.trust_level = 'quarantined' AND NEW.trust_level = 'approved')
        -- Acknowledging a re-review: the reviewer accepts the newer findings.
        OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'approved' AND OLD.review_required)
    ) THEN
        RAISE EXCEPTION 'invalid trust transition % -> %', OLD.trust_level, NEW.trust_level
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- T18 (0018): releasing a quarantined document is an owner's decision. The acting user must
    -- hold an active membership with the system owner role in this workspace.
    IF OLD.trust_level = 'quarantined' AND NEW.trust_level = 'approved' AND NOT EXISTS (
        SELECT 1 FROM public.memberships m
         WHERE m.tenant_id = NEW.tenant_id AND m.user_id = acting_user AND m.status = 'active'
           AND m.role_id = '00000000-0000-7000-8000-000000000101') THEN
        RAISE EXCEPTION 'only an owner approves a quarantined document'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Every review settles a pending re-review; the database clock stamps it.
    NEW.review_required := false;
    NEW.reviewed_at := pg_catalog.clock_timestamp();
    NEW.updated_at := NEW.reviewed_at;
    RETURN NEW;
END
$fn$
"""

# The 0017 guard, restored on downgrade.
_GUARD_0017 = """
CREATE OR REPLACE FUNCTION public.nexus_document_trust_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
DECLARE
    doc_deleted boolean;
    acting_user uuid := public.nexus_ctx_user();
BEGIN
    IF TG_RELID <> 'public.document_trust'::regclass OR TG_OP NOT IN ('INSERT', 'UPDATE')
       OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT d.deleted_at IS NOT NULL INTO doc_deleted FROM public.documents d
     WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.document_id;
    IF doc_deleted IS NULL THEN
        RAISE EXCEPTION 'document not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF doc_deleted THEN
        RAISE EXCEPTION 'document is deleted and its trust can no longer change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'INSERT' THEN
        -- Only a screening result is inserted: never a review decision.
        IF NEW.trust_level NOT IN ('clean', 'flagged') OR NEW.reviewed_by_type IS NOT NULL
           OR NEW.reviewed_by_user_id IS NOT NULL OR NEW.reviewed_at IS NOT NULL
           OR NEW.review_required OR NEW.rescreened_at IS NOT NULL THEN
            RAISE EXCEPTION 'trust starts as a screening result' USING ERRCODE = 'check_violation';
        END IF;
        NEW.screened_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.screened_at;
        RETURN NEW;
    END IF;
    IF (NEW.document_id, NEW.tenant_id, NEW.screening_version, NEW.screened_by,
        NEW.instruction_findings, NEW.flagged_chunks, NEW.superseded, NEW.screened_at,
        NEW.flagged_chunk_indexes)
       IS DISTINCT FROM
       (OLD.document_id, OLD.tenant_id, OLD.screening_version, OLD.screened_by,
        OLD.instruction_findings, OLD.flagged_chunks, OLD.superseded, OLD.screened_at,
        OLD.flagged_chunk_indexes) THEN
        RAISE EXCEPTION 'screening results are immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;

    IF acting_user IS NULL THEN
        -- A system re-screen: stricter or unchanged, never looser, never a review.
        IF (NEW.reviewed_by_type, NEW.reviewed_by_user_id, NEW.reviewed_at)
           IS DISTINCT FROM (OLD.reviewed_by_type, OLD.reviewed_by_user_id, OLD.reviewed_at) THEN
            RAISE EXCEPTION 'only a reviewer changes review columns'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.basis_history_id IS NULL
           OR NEW.basis_history_id IS NOT DISTINCT FROM OLD.basis_history_id
           OR NOT EXISTS (
               SELECT 1 FROM public.document_screening_history h
                WHERE h.tenant_id = NEW.tenant_id AND h.id = NEW.basis_history_id
                  AND h.document_id = NEW.document_id AND h.screened_by = 'rescreen'
                  AND h.trust_after = NEW.trust_level
                  AND h.review_required_after = NEW.review_required) THEN
            RAISE EXCEPTION 'a system update names the new re-screen record it is based on'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NOT (
            (OLD.trust_level = 'clean' AND NEW.trust_level = 'flagged' AND NOT NEW.review_required)
            OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'approved'
                AND NEW.review_required AND NOT OLD.review_required)
        ) THEN
            RAISE EXCEPTION 'invalid re-screen transition % -> %', OLD.trust_level, NEW.trust_level
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.rescreened_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.rescreened_at;
        RETURN NEW;
    END IF;

    -- A review by a user: the re-screen basis is not the reviewer's to change.
    IF (NEW.basis_history_id, NEW.rescreened_at)
       IS DISTINCT FROM (OLD.basis_history_id, OLD.rescreened_at) THEN
        RAISE EXCEPTION 'screening results are immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT (
        (OLD.trust_level = 'clean' AND NEW.trust_level = 'quarantined')
        OR (OLD.trust_level = 'flagged' AND NEW.trust_level IN ('approved', 'quarantined'))
        OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'quarantined')
        OR (OLD.trust_level = 'quarantined' AND NEW.trust_level = 'approved')
        -- Acknowledging a re-review: the reviewer accepts the newer findings.
        OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'approved' AND OLD.review_required)
    ) THEN
        RAISE EXCEPTION 'invalid trust transition % -> %', OLD.trust_level, NEW.trust_level
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Every review settles a pending re-review; the database clock stamps it.
    NEW.review_required := false;
    NEW.reviewed_at := pg_catalog.clock_timestamp();
    NEW.updated_at := NEW.reviewed_at;
    RETURN NEW;
END
$fn$
"""

_REVOKE = "REVOKE ALL ON FUNCTION public.nexus_document_trust_guard() FROM PUBLIC, nexus_app"


def upgrade() -> None:
    op.execute(_GUARD)
    op.execute(_REVOKE)


def downgrade() -> None:
    op.execute(_GUARD_0017)
    op.execute(_REVOKE)
