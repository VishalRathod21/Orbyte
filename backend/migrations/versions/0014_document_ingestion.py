"""Document ingestion: chunk records and ingestion status (task G2.2).

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-25

Migrations 0001-0013 are untouched. Two tables:

* ``document_ingestions``: one row per document, created with the document at upload time. The
  status moves through a fixed state machine enforced by a trigger:

      pending -> processing | cancelled
      processing -> processing (a retry or redelivery) | ready | failed | cancelled | pending
      failed -> pending (a retry request) | cancelled
      ready, cancelled: final

  The chunking and embedding parameters are frozen the first time an attempt records them, so
  every retry of a document produces exactly the same chunks.

* ``document_chunks``: the text of each chunk, with its character offsets into the document's
  normalized text. Append-only: no role may change or remove a chunk (``nexus_immutable_row``).
  Vectors live in Qdrant; a chunk's id is also its point id there, and Qdrant holds no text.

Both tables have forced row-level security: the runtime role reaches only rows of the tenant in its
own transaction context. No other role has any privilege.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"

_INGESTIONS = """
CREATE TABLE public.document_ingestions (
    document_id      uuid PRIMARY KEY,
    tenant_id        uuid NOT NULL,
    status           text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'ready', 'failed', 'cancelled')),
    attempts         integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 100000),
    chunk_size       integer NULL CHECK (chunk_size BETWEEN 200 AND 8000),
    chunk_overlap    integer NULL CHECK (chunk_overlap >= 0),
    embedding_model  text NULL CHECK (embedding_model ~ '^[A-Za-z0-9._:/-]{1,128}$'),
    embedding_dim    integer NULL CHECK (embedding_dim BETWEEN 1 AND 8192),
    chunk_count      integer NULL CHECK (chunk_count BETWEEN 1 AND 1000000),
    error_code       text NULL CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at       timestamptz NULL,
    finished_at      timestamptz NULL,
    CONSTRAINT fk_document_ingestions_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id),
    CONSTRAINT ck_document_ingestions_chunking
        CHECK ((chunk_size IS NULL) = (chunk_overlap IS NULL)
               AND (chunk_overlap IS NULL OR chunk_overlap * 2 <= chunk_size)),
    CONSTRAINT ck_document_ingestions_embedding
        CHECK ((embedding_model IS NULL) = (embedding_dim IS NULL)),
    -- A failure names its cause; nothing else carries an error code.
    CONSTRAINT ck_document_ingestions_error CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    -- Ready means every parameter and the chunk count are known.
    CONSTRAINT ck_document_ingestions_ready CHECK (
        status <> 'ready' OR (chunk_count IS NOT NULL AND chunk_size IS NOT NULL
                              AND embedding_model IS NOT NULL AND finished_at IS NOT NULL)
    )
)
"""

_CHUNKS = """
CREATE TABLE public.document_chunks (
    id              uuid PRIMARY KEY,
    tenant_id       uuid NOT NULL,
    document_id     uuid NOT NULL,
    chunk_index     integer NOT NULL CHECK (chunk_index BETWEEN 0 AND 999999),
    char_start      integer NOT NULL CHECK (char_start >= 0),
    char_end        integer NOT NULL,
    content         text NOT NULL CHECK (char_length(content) BETWEEN 1 AND 8000),
    content_sha256  text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_document_chunks_position UNIQUE (document_id, chunk_index),
    CONSTRAINT uq_document_chunks_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT ck_document_chunks_span
        CHECK (char_end > char_start AND char_end - char_start = char_length(content)),
    CONSTRAINT fk_document_chunks_document FOREIGN KEY (tenant_id, document_id)
        REFERENCES public.documents (tenant_id, id)
)
"""

_INDEXES = [
    "CREATE INDEX ix_document_ingestions_tenant ON public.document_ingestions (tenant_id)",
    "CREATE INDEX ix_document_chunks_tenant_document "
    "ON public.document_chunks (tenant_id, document_id)",
]

_POLICIES = [
    f"CREATE POLICY document_ingestions_app_select ON public.document_ingestions FOR SELECT "
    f"TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY document_ingestions_app_insert ON public.document_ingestions FOR INSERT "
    f"TO nexus_app WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY document_ingestions_app_update ON public.document_ingestions FOR UPDATE "
    f"TO nexus_app USING (tenant_id = {_CTX}) WITH CHECK (tenant_id = {_CTX})",
    f"CREATE POLICY document_chunks_app_select ON public.document_chunks FOR SELECT "
    f"TO nexus_app USING (tenant_id = {_CTX})",
    f"CREATE POLICY document_chunks_app_insert ON public.document_chunks FOR INSERT "
    f"TO nexus_app WITH CHECK (tenant_id = {_CTX})",
]

_GUARD = """
CREATE FUNCTION public.nexus_document_ingestion_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_RELID <> 'public.document_ingestions'::regclass OR TG_OP NOT IN ('INSERT', 'UPDATE')
       OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'pending' OR NEW.attempts <> 0 OR NEW.chunk_size IS NOT NULL
           OR NEW.embedding_model IS NOT NULL OR NEW.chunk_count IS NOT NULL
           OR NEW.error_code IS NOT NULL OR NEW.started_at IS NOT NULL
           OR NEW.finished_at IS NOT NULL THEN
            RAISE EXCEPTION 'an ingestion starts as pending' USING ERRCODE = 'check_violation';
        END IF;
        NEW.created_at := pg_catalog.clock_timestamp();
        NEW.updated_at := NEW.created_at;
        RETURN NEW;
    END IF;
    IF (NEW.document_id, NEW.tenant_id, NEW.created_at)
       IS DISTINCT FROM (OLD.document_id, OLD.tenant_id, OLD.created_at) THEN
        RAISE EXCEPTION 'ingestion identity is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('ready', 'cancelled') THEN
        RAISE EXCEPTION 'ingestion is final (%)', OLD.status
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT (
        (OLD.status = 'pending' AND NEW.status IN ('processing', 'cancelled'))
        OR (OLD.status = 'processing'
            AND NEW.status IN ('processing', 'ready', 'failed', 'cancelled', 'pending'))
        OR (OLD.status = 'failed' AND NEW.status IN ('pending', 'cancelled'))
    ) THEN
        RAISE EXCEPTION 'invalid ingestion transition % -> %', OLD.status, NEW.status
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.attempts < OLD.attempts THEN
        RAISE EXCEPTION 'attempts never decrease' USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Parameters are frozen once recorded: every retry chunks and embeds the same way.
    IF (OLD.chunk_size IS NOT NULL
        AND (NEW.chunk_size, NEW.chunk_overlap)
            IS DISTINCT FROM (OLD.chunk_size, OLD.chunk_overlap))
       OR (OLD.embedding_model IS NOT NULL
           AND (NEW.embedding_model, NEW.embedding_dim)
               IS DISTINCT FROM (OLD.embedding_model, OLD.embedding_dim)) THEN
        RAISE EXCEPTION 'ingestion parameters are frozen' USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.updated_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_document_ingestions_guard BEFORE INSERT OR UPDATE "
    "ON public.document_ingestions FOR EACH ROW "
    "EXECUTE FUNCTION public.nexus_document_ingestion_guard()",
    "CREATE TRIGGER trg_document_ingestions_no_truncate BEFORE TRUNCATE "
    "ON public.document_ingestions FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.nexus_immutable_row()",
    # Chunks are append-only for every role (nexus_immutable_row, migration 0011).
    "CREATE TRIGGER trg_document_chunks_immutable BEFORE UPDATE OR DELETE "
    "ON public.document_chunks FOR EACH ROW EXECUTE FUNCTION public.nexus_immutable_row()",
    "CREATE TRIGGER trg_document_chunks_no_truncate BEFORE TRUNCATE "
    "ON public.document_chunks FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    # Cancel the bootstrap default privileges (nexus_app would otherwise get full DML).
    "REVOKE ALL ON public.document_ingestions FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON public.document_chunks FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_document_ingestion_guard() FROM PUBLIC, nexus_app",
    "GRANT SELECT ON public.document_ingestions TO nexus_app",
    "GRANT INSERT (document_id, tenant_id) ON public.document_ingestions TO nexus_app",
    "GRANT UPDATE (status, attempts, chunk_size, chunk_overlap, embedding_model, embedding_dim, "
    "chunk_count, error_code, started_at, finished_at) ON public.document_ingestions TO nexus_app",
    "GRANT SELECT ON public.document_chunks TO nexus_app",
    "GRANT INSERT (id, tenant_id, document_id, chunk_index, char_start, char_end, content, "
    "content_sha256) ON public.document_chunks TO nexus_app",
]

_TABLES = ("document_ingestions", "document_chunks")


def upgrade() -> None:
    op.execute(_INGESTIONS)
    op.execute(_CHUNKS)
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
    op.execute("DROP TABLE IF EXISTS public.document_chunks")
    op.execute("DROP TABLE IF EXISTS public.document_ingestions")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_document_ingestion_guard()")
