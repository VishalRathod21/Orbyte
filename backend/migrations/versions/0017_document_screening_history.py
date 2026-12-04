"""Re-screening and the G3.5 trust policy: screening history, re-review, judge shadow log.

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-27

Migrations 0001-0016 are untouched (0017 replaces the trust guard function by ``CREATE OR
REPLACE``; the 0015 file itself is unchanged). Approved policy (G3.5 A3, ADR-0039):

* Screening rules improve, so documents already screened must be screened again. Every screening
  run (ingestion, legacy re-index, re-screen) appends one row to **document_screening_history**,
  which no role may change or delete. A re-screen with the version of the latest record is a no-op.
* A re-screen may only make trust stricter, never looser:

      clean       + findings      -> flagged                 (automatic, audited)
      approved    + new findings  -> approved, review_required = true   (audited)
      flagged     + no findings   -> flagged                 (never cleared automatically)
      anything else               -> unchanged (history only)

  ``review_required`` marks an approved document whose newer screening found something the
  reviewer did not accept; retrieval treats it exactly like any approved document. A reviewer
  clears it by acknowledging (approved -> approved) or by quarantining.
* Nothing moves to ``clean`` or ``flagged`` by review, nothing becomes ``approved`` without a
  user, and a deleted document's trust never changes (all as in 0015).

``document_trust`` keeps its screening columns exactly as 0015 wrote them (the first screening;
still not updatable by any role) and gains ``review_required``, ``flagged_chunk_indexes`` (which
chunks that screening flagged, at most 10,000; NULL for rows screened before 0017),
``basis_history_id`` and ``rescreened_at``. ``basis_history_id`` names the history record behind a
stricter re-screen outcome (the screening a reviewer then acknowledges or quarantines); NULL means
the level is still based on the first screening. ``screened_by`` may now be ``rescreen`` (a
document first screened by a re-screen). A flagged row may carry zero findings in its first
screening only when a re-screen record is its basis. ``document_ingestion_progress`` (0016) gains
the chunk positions too, so a large document's trust record gets them.

How the guard tells a re-screen from a review: a review runs as a user (``nexus_ctx_user()`` set,
and the 0015 update policy binds the reviewer to that user); a re-screen runs in a task context,
with no user. A context without a user (a task, or an API key) can therefore only make trust
stricter: it can never approve, clear a re-review, change reviewer columns or touch a deleted
document.

**document_judge_verdicts** (append-only) records the G3.5 A1 shadow judge's verdicts for
measurement: counts, versions and timing only, never text. Nothing reads it to decide trust.

All new tables have forced row-level security; the runtime role may only insert and read its own
tenant's rows.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"
_VERSION = "'^[a-z0-9][a-z0-9.-]{0,31}$'"

_TRUST_COLUMNS = [
    "ALTER TABLE public.document_trust ADD COLUMN review_required boolean NOT NULL DEFAULT false",
    "ALTER TABLE public.document_trust ADD COLUMN flagged_chunk_indexes integer[] NULL",
    "ALTER TABLE public.document_trust ADD COLUMN basis_history_id uuid NULL",
    "ALTER TABLE public.document_trust ADD COLUMN rescreened_at timestamptz NULL",
    # Flagged by a re-screen: the first screening found nothing, the basis record did.
    "ALTER TABLE public.document_trust DROP CONSTRAINT ck_document_trust_flagged",
    "ALTER TABLE public.document_trust ADD CONSTRAINT ck_document_trust_flagged CHECK "
    "(trust_level <> 'flagged' OR instruction_findings > 0 OR basis_history_id IS NOT NULL)",
    "ALTER TABLE public.document_trust DROP CONSTRAINT document_trust_screened_by_check",
    "ALTER TABLE public.document_trust ADD CONSTRAINT ck_document_trust_screened_by "
    "CHECK (screened_by IN ('ingestion', 'reindex', 'rescreen'))",
    "ALTER TABLE public.document_trust ADD CONSTRAINT ck_document_trust_review_required "
    "CHECK (NOT review_required OR trust_level = 'approved')",
    "ALTER TABLE public.document_trust ADD CONSTRAINT ck_document_trust_indexes "
    "CHECK (flagged_chunk_indexes IS NULL OR cardinality(flagged_chunk_indexes) <= 10000)",
    # The checkpoint of a large document (0016) carries the indexes to its trust record too.
    "ALTER TABLE public.document_ingestion_progress ADD COLUMN flagged_chunk_indexes integer[] "
    "NULL CHECK (flagged_chunk_indexes IS NULL OR cardinality(flagged_chunk_indexes) <= 10000)",
]

_HISTORY = f"""
CREATE TABLE public.document_screening_history (
    id                     uuid PRIMARY KEY,
    tenant_id              uuid NOT NULL,
    document_id            uuid NOT NULL,
    screening_version      text NOT NULL CHECK (screening_version ~ {_VERSION}),
    screened_by            text NOT NULL
        CHECK (screened_by IN ('ingestion', 'reindex', 'rescreen')),
    instruction_findings   integer NOT NULL CHECK (instruction_findings BETWEEN 0 AND 100000000),
    flagged_chunks         integer NOT NULL CHECK (flagged_chunks BETWEEN 0 AND 1000000),
    superseded             boolean NOT NULL,
    flagged_chunk_indexes  integer[] NOT NULL CHECK (cardinality(flagged_chunk_indexes) <= 10000),
    trust_before           text NULL
        CHECK (trust_before IN ('clean', 'flagged', 'approved', 'quarantined')),
    trust_after            text NOT NULL
        CHECK (trust_after IN ('clean', 'flagged', 'approved', 'quarantined')),
    review_required_after  boolean NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT fk_document_screening_history_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    CONSTRAINT uq_document_screening_history_tenant_id UNIQUE (tenant_id, id),
    CONSTRAINT ck_document_screening_history_review
        CHECK (NOT review_required_after OR trust_after = 'approved')
)
"""

# The basis must be a history record of the same tenant and document.
_BASIS_FK = (
    "ALTER TABLE public.document_trust ADD CONSTRAINT fk_document_trust_basis_history "
    "FOREIGN KEY (tenant_id, basis_history_id) "
    "REFERENCES public.document_screening_history (tenant_id, id)"
)

_JUDGE = f"""
CREATE TABLE public.document_judge_verdicts (
    id                 uuid PRIMARY KEY,
    tenant_id          uuid NOT NULL,
    document_id        uuid NOT NULL,
    judge_version      text NOT NULL CHECK (judge_version ~ {_VERSION}),
    screening_version  text NOT NULL CHECK (screening_version ~ {_VERSION}),
    model_alias        text NOT NULL CHECK (model_alias ~ '^[a-z0-9][a-z0-9._-]{{0,63}}$'),
    candidates         integer NOT NULL CHECK (candidates BETWEEN 0 AND 1000000),
    judged             integer NOT NULL CHECK (judged BETWEEN 0 AND 1000000),
    injection_votes    integer NOT NULL CHECK (injection_votes BETWEEN 0 AND 1000000),
    errors             integer NOT NULL CHECK (errors BETWEEN 0 AND 1000000),
    latency_ms         integer NOT NULL CHECK (latency_ms BETWEEN 0 AND 86400000),
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT fk_document_judge_verdicts_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    CONSTRAINT ck_document_judge_verdicts_counts
        CHECK (judged <= candidates AND injection_votes <= judged)
)
"""

_INDEXES = [
    "CREATE INDEX ix_document_screening_history_document "
    "ON public.document_screening_history (tenant_id, document_id, created_at)",
    "CREATE INDEX ix_document_judge_verdicts_document "
    "ON public.document_judge_verdicts (tenant_id, document_id)",
]

_POLICIES = [
    f"CREATE POLICY document_screening_history_app_select ON public.document_screening_history "
    f"FOR SELECT TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY document_screening_history_app_insert ON public.document_screening_history "
    f"FOR INSERT TO nexus_app WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY document_judge_verdicts_app_select ON public.document_judge_verdicts "
    f"FOR SELECT TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY document_judge_verdicts_app_insert ON public.document_judge_verdicts "
    f"FOR INSERT TO nexus_app WITH CHECK (tenant_id = {_CTX})",
    # A re-screen runs without a user; the 0015 policy only admits updates by the acting user.
    # The guard below limits what such an update may do.
    f"CREATE POLICY document_trust_system_update ON public.document_trust FOR UPDATE "
    f"TO nexus_app USING (tenant_id = {_CTX} AND public.nexus_ctx_user() IS NULL) "
    f"WITH CHECK (tenant_id = {_CTX} AND public.nexus_ctx_user() IS NULL)",
]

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
    -- Every review settles a pending re-review; the database clock stamps it.
    NEW.review_required := false;
    NEW.reviewed_at := pg_catalog.clock_timestamp();
    NEW.updated_at := NEW.reviewed_at;
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_document_screening_history_immutable BEFORE UPDATE OR DELETE "
    "ON public.document_screening_history FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_document_screening_history_no_truncate BEFORE TRUNCATE "
    "ON public.document_screening_history FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_document_judge_verdicts_immutable BEFORE UPDATE OR DELETE "
    "ON public.document_judge_verdicts FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_document_judge_verdicts_no_truncate BEFORE TRUNCATE "
    "ON public.document_judge_verdicts FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    "REVOKE ALL ON public.document_screening_history "
    "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON public.document_judge_verdicts "
    "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_document_trust_guard() FROM PUBLIC, nexus_app",
    "GRANT SELECT ON public.document_screening_history TO nexus_app",
    "GRANT INSERT (id, tenant_id, document_id, screening_version, screened_by, "
    "instruction_findings, flagged_chunks, superseded, flagged_chunk_indexes, trust_before, "
    "trust_after, review_required_after) ON public.document_screening_history TO nexus_app",
    "GRANT SELECT ON public.document_judge_verdicts TO nexus_app",
    "GRANT INSERT (id, tenant_id, document_id, judge_version, screening_version, model_alias, "
    "candidates, judged, injection_votes, errors, latency_ms) "
    "ON public.document_judge_verdicts TO nexus_app",
    # Trust: the chunk positions are recorded at insert.
    "GRANT INSERT (flagged_chunk_indexes) ON public.document_trust TO nexus_app",
    "GRANT INSERT (flagged_chunk_indexes) ON public.document_ingestion_progress TO nexus_app",
    # A re-screen changes the level, the re-review flag and its basis only; the first screening's
    # columns keep no UPDATE privilege (0015).
    "GRANT UPDATE (review_required, basis_history_id) ON public.document_trust TO nexus_app",
]

_TABLES = ("document_screening_history", "document_judge_verdicts")

# The 0015 guard, restored on downgrade.
_GUARD_0015 = """
CREATE OR REPLACE FUNCTION public.nexus_document_trust_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
DECLARE
    doc_deleted boolean;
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
        IF NEW.trust_level NOT IN ('clean', 'flagged') OR NEW.reviewed_by_type IS NOT NULL
           OR NEW.reviewed_by_user_id IS NOT NULL OR NEW.reviewed_at IS NOT NULL THEN
            RAISE EXCEPTION 'trust starts as a screening result' USING ERRCODE = 'check_violation';
        END IF;
        NEW.screened_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.screened_at;
        RETURN NEW;
    END IF;
    IF (NEW.document_id, NEW.tenant_id, NEW.screening_version, NEW.screened_by,
        NEW.instruction_findings, NEW.flagged_chunks, NEW.superseded, NEW.screened_at)
       IS DISTINCT FROM
       (OLD.document_id, OLD.tenant_id, OLD.screening_version, OLD.screened_by,
        OLD.instruction_findings, OLD.flagged_chunks, OLD.superseded, OLD.screened_at) THEN
        RAISE EXCEPTION 'screening results are immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT (
        (OLD.trust_level = 'clean' AND NEW.trust_level = 'quarantined')
        OR (OLD.trust_level = 'flagged' AND NEW.trust_level IN ('approved', 'quarantined'))
        OR (OLD.trust_level = 'approved' AND NEW.trust_level = 'quarantined')
        OR (OLD.trust_level = 'quarantined' AND NEW.trust_level = 'approved')
    ) THEN
        RAISE EXCEPTION 'invalid trust transition % -> %', OLD.trust_level, NEW.trust_level
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.reviewed_at := pg_catalog.clock_timestamp();
    NEW.updated_at := NEW.reviewed_at;
    RETURN NEW;
END
$fn$
"""


def upgrade() -> None:
    for ddl in _TRUST_COLUMNS:
        op.execute(ddl)
    op.execute(_HISTORY)
    op.execute(_BASIS_FK)
    op.execute(_JUDGE)
    for ddl in _INDEXES:
        op.execute(ddl)
    for table in _TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    op.execute(_GUARD)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("ALTER TABLE public.document_trust DROP CONSTRAINT fk_document_trust_basis_history")
    op.execute("DROP TABLE IF EXISTS public.document_judge_verdicts")
    op.execute("DROP TABLE IF EXISTS public.document_screening_history")
    op.execute("DROP POLICY IF EXISTS document_trust_system_update ON public.document_trust")
    op.execute(_GUARD_0015)
    op.execute("REVOKE ALL ON FUNCTION public.nexus_document_trust_guard() FROM PUBLIC, nexus_app")
    op.execute("ALTER TABLE public.document_trust DROP CONSTRAINT ck_document_trust_indexes")
    op.execute(
        "ALTER TABLE public.document_trust DROP CONSTRAINT ck_document_trust_review_required"
    )
    op.execute("ALTER TABLE public.document_trust DROP CONSTRAINT ck_document_trust_screened_by")
    # NOT VALID: rows written by re-screens may exist; the narrower rules bind new rows only.
    op.execute(
        "ALTER TABLE public.document_trust ADD CONSTRAINT document_trust_screened_by_check "
        "CHECK (screened_by IN ('ingestion', 'reindex')) NOT VALID"
    )
    op.execute("ALTER TABLE public.document_trust DROP CONSTRAINT ck_document_trust_flagged")
    op.execute(
        "ALTER TABLE public.document_trust ADD CONSTRAINT ck_document_trust_flagged "
        "CHECK (trust_level <> 'flagged' OR instruction_findings > 0) NOT VALID"
    )
    op.execute("ALTER TABLE public.document_trust DROP COLUMN basis_history_id")
    op.execute("ALTER TABLE public.document_ingestion_progress DROP COLUMN flagged_chunk_indexes")
    op.execute("ALTER TABLE public.document_trust DROP COLUMN rescreened_at")
    op.execute("ALTER TABLE public.document_trust DROP COLUMN flagged_chunk_indexes")
    op.execute("ALTER TABLE public.document_trust DROP COLUMN review_required")
