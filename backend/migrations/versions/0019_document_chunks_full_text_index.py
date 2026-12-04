"""Full-text index on chunk text for exact-term retrieval (G3.5 follow-up, Module 2).

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-28

Migrations 0001-0018 are untouched. No table, column, policy or grant changes.

Dense retrieval misses passages whose only link to a question is a rare name or identifier in a
long list (codename registers, rosters). Retrieval now also asks PostgreSQL which chunks contain
the question's words (``repository.lexical_search``). This migration adds the index that query
uses:

    ix_document_chunks_content_fts  GIN (to_tsvector('simple', content))

* ``simple`` configuration: lower-cased words, no stemming and no stop-word list, so identifiers
  and names match exactly and the result does not depend on a language dictionary.
* An expression index: nothing is stored in the row, ``document_chunks`` stays append-only and its
  columns and grants are unchanged. Row-level security applies to every query that uses the index
  exactly as before (the index is not a separate access path).
* The index is built inside the migration transaction. On a large existing table this blocks
  chunk inserts (ingestion) for the duration of the build; searches are not blocked. Run the
  migration job while ingestion is quiet.

Downgrade drops the index. Lexical retrieval then still works (the query does not need the index)
but scans the workspace's chunks; turn it off with ``NEXUS_RAG_LEXICAL=false`` in that case.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX ix_document_chunks_content_fts ON public.document_chunks "
        "USING gin (to_tsvector('simple', content))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.ix_document_chunks_content_fts")
