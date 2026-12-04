"""Document trust: ingestion-time screening results and review decisions (task G2.10).

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-26

Migrations 0001-0014 are untouched. Why a migration at all: the existing tables cannot hold a
changeable trust decision. ``documents`` may change only by soft deletion, ``document_chunks`` is
append-only and ``document_ingestions`` is a guarded lifecycle that ends at ``ready``. A review
decision changes after ingestion, so it needs its own row.

One table, ``document_trust``: one row per screened document.

* **Screening results** (immutable once written): the screening rules version, where it ran
  (``ingestion``, or ``reindex`` for a document ingested before this migration), the number of
  instruction-like sentences found in the document's canonical text, how many chunks contain one,
  and whether the text carries a superseded-version marker.
* **Trust level**, a small state machine enforced by a trigger::

      clean        (inserted: no instruction-like text found)   -> quarantined
      flagged      (inserted: instruction-like text found)      -> approved | quarantined
      approved     (a reviewer accepted a flagged document)     -> quarantined
      quarantined  (a reviewer excluded the document)           -> approved

  A row is inserted only as ``clean`` or ``flagged``, consistent with its findings. Nothing ever
  moves *to* ``clean`` or ``flagged``: an approval is always a recorded human decision, and no code
  path (re-indexing included) can upgrade a document by writing the row again.
* **Reviews** are attributed to the acting user (row-level security binds the reviewer to the
  transaction's user), stamped by the database clock, and refused for deleted documents.

Row-level security is enabled and forced; the runtime role reaches only its own tenant's rows and
may update only the review columns. No role may delete or truncate. Documents without a row (those
ingested before this migration and not re-indexed since) are reported as ``unscreened``.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"

_TABLE = """
CREATE TABLE public.document_trust (
    document_id           uuid PRIMARY KEY,
    tenant_id             uuid NOT NULL,
    trust_level           text NOT NULL
        CHECK (trust_level IN ('clean', 'flagged', 'approved', 'quarantined')),
    screening_version     text NOT NULL CHECK (screening_version ~ '^[a-z0-9][a-z0-9.-]{0,31}$'),
    screened_by           text NOT NULL CHECK (screened_by IN ('ingestion', 'reindex')),
    instruction_findings  integer NOT NULL CHECK (instruction_findings BETWEEN 0 AND 100000000),
    flagged_chunks        integer NOT NULL CHECK (flagged_chunks BETWEEN 0 AND 1000000),
    superseded            boolean NOT NULL,
    screened_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    reviewed_by_type      text NULL CHECK (reviewed_by_type = 'user'),
    reviewed_by_user_id   uuid NULL REFERENCES public.users (id),
    reviewed_at           timestamptz NULL,
    updated_at            timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT fk_document_trust_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    -- A screening result names its own level: clean means nothing was found, flagged means
    -- something was. The findings never change, so these hold for the row's whole life.
    CONSTRAINT ck_document_trust_clean CHECK (trust_level <> 'clean' OR instruction_findings = 0),
    CONSTRAINT ck_document_trust_flagged
        CHECK (trust_level <> 'flagged' OR instruction_findings > 0),
    -- Screening levels carry no reviewer; review levels always carry one.
    CONSTRAINT ck_document_trust_review CHECK (
        (trust_level IN ('clean', 'flagged') AND reviewed_by_type IS NULL
            AND reviewed_by_user_id IS NULL AND reviewed_at IS NULL)
        OR (trust_level IN ('approved', 'quarantined') AND reviewed_by_type = 'user'
            AND reviewed_by_user_id IS NOT NULL AND reviewed_at IS NOT NULL)
    )
)
"""

_INDEXES = [
    # Review queue and the retrieval exclusion list: a tenant's documents by level.
    "CREATE INDEX ix_document_trust_tenant_level ON public.document_trust (tenant_id, trust_level)",
]

_POLICIES = [
    f"CREATE POLICY document_trust_app_select ON public.document_trust FOR SELECT "
    f"TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY document_trust_app_insert ON public.document_trust FOR INSERT "
    f"TO nexus_app WITH CHECK (tenant_id = {_CTX})",
    f"""
    CREATE POLICY document_trust_app_update ON public.document_trust FOR UPDATE TO nexus_app
    USING (tenant_id = {_CTX})
    WITH CHECK (
        tenant_id = {_CTX}
        AND reviewed_by_type = 'user'
        AND reviewed_by_user_id = public.nexus_ctx_user()
    )
    """,
]

_GUARD = """
CREATE FUNCTION public.nexus_document_trust_guard() RETURNS trigger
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
        -- Only a screening result is inserted: never a review decision.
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
    -- The database clock stamps the review, whatever the statement supplied.
    NEW.reviewed_at := pg_catalog.clock_timestamp();
    NEW.updated_at := NEW.reviewed_at;
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_document_trust_guard BEFORE INSERT OR UPDATE ON public.document_trust "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_document_trust_guard()",
    # Rows are never removed, by any role (nexus_immutable_row, migration 0011).
    "CREATE TRIGGER trg_document_trust_no_delete BEFORE DELETE ON public.document_trust "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_document_trust_no_truncate BEFORE TRUNCATE ON public.document_trust "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    # Cancel the bootstrap default privileges (nexus_app would otherwise get full DML).
    "REVOKE ALL ON public.document_trust FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_document_trust_guard() FROM PUBLIC, nexus_app",
    "GRANT SELECT ON public.document_trust TO nexus_app",
    # Timestamps and review columns are not insertable.
    "GRANT INSERT (document_id, tenant_id, trust_level, screening_version, screened_by, "
    "instruction_findings, flagged_chunks, superseded) ON public.document_trust TO nexus_app",
    # Reviews only.
    "GRANT UPDATE (trust_level, reviewed_by_type, reviewed_by_user_id, reviewed_at) "
    "ON public.document_trust TO nexus_app",
]


def upgrade() -> None:
    op.execute(_TABLE)
    for ddl in _INDEXES:
        op.execute(ddl)
    op.execute("ALTER TABLE public.document_trust ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.document_trust FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    op.execute(_GUARD)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.document_trust")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_document_trust_guard()")
