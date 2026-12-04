"""Documents: tenant-isolated metadata for uploaded files (task G2.1).

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-24

Migrations 0001-0012 are untouched. This adds one table. Chunk and embedding records belong to
the ingestion milestone (G2.2) and are deliberately not created here.

**What a row holds.** Metadata only: the file name, content type, size, SHA-256 and the object
storage key of the original bytes. The content itself lives in object storage, never in the row.

**Isolation.** Row-level security is enabled and forced. The runtime role may insert only for the
tenant and principal of its own transaction context, and may read and update only rows of that
tenant. No other role has any privilege on the table.

**Deletion is soft and final.** The runtime role has no DELETE privilege (the catalog-wide rule
for every table) and may UPDATE only the deletion columns. A trigger allows exactly one change to
a row: setting ``deleted_at`` on a live document, attributed to the acting principal. A deleted
row can't be changed again, so it can't be undeleted, and TRUNCATE is refused.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CTX = "public.nexus_ctx_tenant()"
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024

_TABLE = f"""
CREATE TABLE public.documents (
    id                     uuid PRIMARY KEY,
    tenant_id              uuid NOT NULL REFERENCES public.tenants (id),
    -- A display name, never a path: no control characters, '/' or '\\'.
    filename               text NOT NULL CHECK (
        char_length(filename) BETWEEN 1 AND 255
        AND filename !~ '[[:cntrl:]/\\\\]'
        AND filename = btrim(filename)
        AND filename NOT IN ('.', '..')
    ),
    content_type           text NOT NULL CHECK (content_type IN ('text/plain', 'text/markdown')),
    size_bytes             bigint NOT NULL CHECK (size_bytes BETWEEN 1 AND {MAX_DOCUMENT_BYTES}),
    content_sha256         text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{{64}}$'),
    storage_key            text NOT NULL CHECK (char_length(storage_key) BETWEEN 1 AND 1024),
    created_by_type        text NOT NULL CHECK (created_by_type IN ('user', 'api_key')),
    created_by_user_id     uuid NULL REFERENCES public.users (id),
    created_by_api_key_id  uuid NULL,
    created_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    deleted_at             timestamptz NULL,
    deleted_by_type        text NULL CHECK (deleted_by_type IN ('user', 'api_key')),
    deleted_by_user_id     uuid NULL REFERENCES public.users (id),
    deleted_by_api_key_id  uuid NULL,
    CONSTRAINT uq_documents_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT uq_documents_storage_key UNIQUE (storage_key),
    -- The key is derived from the row's own tenant and id: a row can't point at another
    -- tenant's (or another document's) object.
    CONSTRAINT ck_documents_storage_key CHECK (
        storage_key = 'tenants/' || tenant_id::text || '/documents/' || id::text || '/original'
    ),
    CONSTRAINT ck_documents_creator CHECK (
        (created_by_type = 'user' AND created_by_user_id IS NOT NULL
            AND created_by_api_key_id IS NULL)
        OR (created_by_type = 'api_key' AND created_by_api_key_id IS NOT NULL
            AND created_by_user_id IS NULL)
    ),
    -- Live: no deletion fields. Deleted: a time and exactly one acting principal.
    CONSTRAINT ck_documents_deletion CHECK (
        (deleted_at IS NULL AND deleted_by_type IS NULL AND deleted_by_user_id IS NULL
            AND deleted_by_api_key_id IS NULL)
        OR (deleted_at IS NOT NULL AND deleted_by_type = 'user'
            AND deleted_by_user_id IS NOT NULL AND deleted_by_api_key_id IS NULL)
        OR (deleted_at IS NOT NULL AND deleted_by_type = 'api_key'
            AND deleted_by_api_key_id IS NOT NULL AND deleted_by_user_id IS NULL)
    ),
    CONSTRAINT fk_documents_created_api_key FOREIGN KEY (tenant_id, created_by_api_key_id)
        REFERENCES public.api_keys (tenant_id, id),
    CONSTRAINT fk_documents_deleted_api_key FOREIGN KEY (tenant_id, deleted_by_api_key_id)
        REFERENCES public.api_keys (tenant_id, id)
)
"""

# Listing: a tenant's live documents, newest first (UUIDv7 ids sort by creation time).
_INDEX = (
    "CREATE INDEX ix_documents_tenant_live ON public.documents (tenant_id, id DESC) "
    "WHERE deleted_at IS NULL"
)

_POLICIES = [
    f"""
    CREATE POLICY documents_app_insert ON public.documents FOR INSERT TO nexus_app
    WITH CHECK (
        tenant_id = {_CTX}
        AND deleted_at IS NULL
        AND (   (created_by_type = 'user' AND created_by_user_id = public.nexus_ctx_user())
             OR (created_by_type = 'api_key' AND public.nexus_ctx_user() IS NULL))
    )
    """,
    f"CREATE POLICY documents_app_select ON public.documents FOR SELECT TO nexus_app "
    f"USING (tenant_id = {_CTX})",
    f"""
    CREATE POLICY documents_app_update ON public.documents FOR UPDATE TO nexus_app
    USING (tenant_id = {_CTX})
    WITH CHECK (
        tenant_id = {_CTX}
        AND (   (deleted_by_type = 'user' AND deleted_by_user_id = public.nexus_ctx_user())
             OR (deleted_by_type = 'api_key' AND public.nexus_ctx_user() IS NULL))
    )
    """,
]

_SOFT_DELETE = """
CREATE FUNCTION public.nexus_document_soft_delete() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $fn$
BEGIN
    IF TG_RELID <> 'public.documents'::regclass OR TG_OP <> 'UPDATE'
       OR TG_WHEN <> 'BEFORE' OR TG_LEVEL <> 'ROW' THEN
        RAISE EXCEPTION 'invalid trigger context' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.deleted_at IS NOT NULL THEN
        RAISE EXCEPTION 'document is deleted and can no longer change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.deleted_at IS NULL THEN
        RAISE EXCEPTION 'the only permitted change to a document is deleting it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Everything except the deletion fields is immutable, for every role.
    IF (NEW.id, NEW.tenant_id, NEW.filename, NEW.content_type, NEW.size_bytes,
        NEW.content_sha256, NEW.storage_key, NEW.created_by_type, NEW.created_by_user_id,
        NEW.created_by_api_key_id, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.tenant_id, OLD.filename, OLD.content_type, OLD.size_bytes,
        OLD.content_sha256, OLD.storage_key, OLD.created_by_type, OLD.created_by_user_id,
        OLD.created_by_api_key_id, OLD.created_at) THEN
        RAISE EXCEPTION 'document metadata is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- The database clock stamps the deletion, whatever the statement supplied.
    NEW.deleted_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END
$fn$
"""

_TRIGGERS = [
    "CREATE TRIGGER trg_documents_soft_delete BEFORE UPDATE ON public.documents "
    "FOR EACH ROW EXECUTE FUNCTION public.nexus_document_soft_delete()",
    # nexus_immutable_row (migration 0011) refuses TRUNCATE for every role.
    "CREATE TRIGGER trg_documents_no_truncate BEFORE TRUNCATE ON public.documents "
    "FOR EACH STATEMENT EXECUTE FUNCTION public.nexus_immutable_row()",
]

_GRANTS = [
    # Cancel the bootstrap default privileges (nexus_app would otherwise get full DML).
    "REVOKE ALL ON public.documents FROM PUBLIC, nexus_app, nexus_recon, nexus_ledger",
    "REVOKE ALL ON FUNCTION public.nexus_document_soft_delete() FROM PUBLIC, nexus_app",
    "GRANT SELECT ON public.documents TO nexus_app",
    # created_at and the deletion fields are not insertable.
    "GRANT INSERT (id, tenant_id, filename, content_type, size_bytes, content_sha256, "
    "storage_key, created_by_type, created_by_user_id, created_by_api_key_id) "
    "ON public.documents TO nexus_app",
    # Soft deletion only. No DELETE privilege exists for any runtime role.
    "GRANT UPDATE (deleted_at, deleted_by_type, deleted_by_user_id, deleted_by_api_key_id) "
    "ON public.documents TO nexus_app",
]


def upgrade() -> None:
    op.execute(_TABLE)
    op.execute(_INDEX)
    op.execute("ALTER TABLE public.documents ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.documents FORCE ROW LEVEL SECURITY")
    for ddl in _POLICIES:
        op.execute(ddl)
    op.execute(_SOFT_DELETE)
    for ddl in _TRIGGERS:
        op.execute(ddl)
    for ddl in _GRANTS:
        op.execute(ddl)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.documents")
    op.execute("DROP FUNCTION IF EXISTS public.nexus_document_soft_delete()")
