"""Document ingestion progress: a resumable indexing checkpoint (task G3.5 C, ADR-0038).

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-27

Migrations 0001-0015 are untouched. Large documents are now indexed in chunk ranges (one task per
range, chained on the ``ingest_bulk`` queue) instead of in one long task, so a small upload no
longer waits behind a large one and a retry resumes where the last range ended instead of
re-embedding the whole document. That needs durable state the existing tables can't hold:
``document_ingestions`` is a guarded lifecycle without a position, and ``document_trust`` may only
be written when the document becomes ready (no document is searchable unscreened).

One table, ``document_ingestion_progress``: one row per document indexed in ranges.

* ``total_chunks``: the number of stored chunks, fixed when the row is created.
* ``indexed_chunks``: how many chunks (from position 0) have their vectors stored. It only ever
  grows, never past ``total_chunks``; the worker advances it with a compare-and-set, so of two
  duplicate deliveries of one range only one moves it forward.
* The **screening result** computed from the whole document before indexing starts (version,
  level, counts). It is immutable and is copied into ``document_trust`` in the same transaction
  that marks the ingestion ``ready``, exactly as before. Recording it here only avoids screening a
  10 MiB document twice; it is not a trust decision and retrieval never reads it.

Row-level security is enabled and forced; the runtime role reaches only its own tenant's rows, may
insert a row and may update only ``indexed_chunks``. No role may delete or truncate.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"

_TABLE = """
CREATE TABLE public.document_ingestion_progress (
    document_id           uuid PRIMARY KEY,
    tenant_id             uuid NOT NULL,
    total_chunks          integer NOT NULL CHECK (total_chunks BETWEEN 1 AND 1000000),
    indexed_chunks        integer NOT NULL DEFAULT 0 CHECK (indexed_chunks >= 0),
    screening_version     text NOT NULL CHECK (screening_version ~ '^[a-z0-9][a-z0-9.-]{0,31}$'),
    trust_level           text NOT NULL CHECK (trust_level IN ('clean', 'flagged')),
    instruction_findings  integer NOT NULL CHECK (instruction_findings BETWEEN 0 AND 100000000),
    flagged_chunks        integer NOT NULL CHECK (flagged_chunks BETWEEN 0 AND 1000000),
    superseded            boolean NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at            timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT fk_document_ingestion_progress_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    CONSTRAINT ck_document_ingestion_progress_range CHECK (indexed_chunks <= total_chunks),
    CONSTRAINT ck_document_ingestion_progress_level CHECK (
        (trust_level = 'clean' AND instruction_findings = 0)
        OR (trust_level = 'flagged' AND instruction_findings > 0)
    )
)
"""

_INDEXES = [
    "CREATE INDEX ix_document_ingestion_progress_tenant "
    "ON public.document_ingestion_progress (tenant_id)",
]

_POLICIES = [
    f"CREATE POLICY document_ingestion_progress_app_select ON public.document_ingestion_progress "
    f"FOR SELECT TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY document_ingestion_progress_app_insert ON public.document_ingestion_progress "
    f"FOR INSERT TO nexus_app WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY document_ingestion_progress_app_update ON public.document_ingestion_progress "
    f"FOR UPDATE TO nexus_app USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
]

_GUARD = """
CREATE FUNCTION public.nexus_document_ingestion_progress_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_RELID <> 'public.document_ingestion_progress'::regclass
       OR TG_OP NOT IN ('INSERT', 'UPDATE') OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.indexed_chunks <> 0 THEN
            RAISE EXCEPTION 'progress starts at zero' USING ERRCODE = 'check_violation';
        END IF;
        NEW.created_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.created_at;
        RETURN NEW;
    END IF;
    IF (NEW.document_id, NEW.tenant_id, NEW.total_chunks, NEW.screening_version, NEW.trust_level,
        NEW.instruction_findings, NEW.flagged_chunks, NEW.superseded, NEW.created_at)
       IS DISTINCT FROM
       (OLD.document_id, OLD.tenant_id, OLD.total_chunks, OLD.screening_version, OLD.trust_level,
        OLD.instruction_findings, OLD.flagged_chunks, OLD.superseded, OLD.created_at) THEN
        RAISE EXCEPTION 'progress identity and screening are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.indexed_chunks <= OLD.indexed_chunks THEN
        RAISE EXCEPTION 'progress only moves forward' USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.updated_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_document_ingestion_progress_guard BEFORE INSERT OR UPDATE "
    "ON public.document_ingestion_progress FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_document_ingestion_progress_guard()",
    # Rows are never removed, by any role (nexus_immutable_row, migration 0011).
    "CREATE TRIGGER trg_document_ingestion_progress_no_delete BEFORE DELETE "
    "ON public.document_ingestion_progress FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_document_ingestion_progress_no_truncate BEFORE TRUNCATE "
    "ON public.document_ingestion_progress FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    # Cancel the bootstrap default privileges (nexus_app would otherwise get full DML).
    "REVOKE ALL ON public.document_ingestion_progress "
    "FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_document_ingestion_progress_guard() "
    "FROM PUBLIC, nexus_app",
    "GRANT SELECT ON public.document_ingestion_progress TO nexus_app",
    "GRANT INSERT (document_id, tenant_id, total_chunks, screening_version, trust_level, "
    "instruction_findings, flagged_chunks, superseded) "
    "ON public.document_ingestion_progress TO nexus_app",
    "GRANT UPDATE (indexed_chunks) ON public.document_ingestion_progress TO nexus_app",
]


def upgrade() -> None:
    op.execute(_TABLE)
    for ddl in _INDEXES:
        op.execute(ddl)
    op.execute("ALTER TABLE public.document_ingestion_progress ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.document_ingestion_progress FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    op.execute(_GUARD)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.document_ingestion_progress")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_document_ingestion_progress_guard()")
