"""Baseline: verify database prerequisites created by the superuser bootstrap.

Revision ID: 0001
Revises:
Create Date: 2026-11-21

No tables yet (M0). This revision fails fast if the database was not bootstrapped with
deploy/postgres/bootstrap.sql (pgvector/citext extensions, schema ownership), so a misconfigured
environment is caught at migration time rather than at the first query.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DO $check$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                RAISE EXCEPTION 'pgvector extension missing: run deploy/postgres/bootstrap.sql';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'citext') THEN
                RAISE EXCEPTION 'citext extension missing: run deploy/postgres/bootstrap.sql';
            END IF;
            IF (SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'public')
                <> current_user THEN
                RAISE EXCEPTION 'schema public must be owned by the migration role (%)',
                    current_user;
            END IF;
        END
        $check$;
        """
    )


def downgrade() -> None:
    # Nothing to undo: extensions and roles belong to the bootstrap, not to migrations.
    pass
