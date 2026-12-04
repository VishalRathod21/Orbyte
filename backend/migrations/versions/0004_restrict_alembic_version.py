"""Restrict migration state to the migration role.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-21

``alembic_version`` is created by Alembic (as nexus_owner) on the first ``nexus migrate`` run. The
bootstrap's default privileges therefore granted nexus_app table-wide DML on it, letting the
runtime role rewrite or delete migration state. The application never reads it (neither the
runtime nor /readyz), so least privilege means no access at all.

Applies to both paths:
* fresh databases: the table is created with default privileges, then revoked here;
* existing databases already at 0003: upgrading revokes the previously granted privileges.

bootstrap.sql no longer grants on existing tables, so re-running it cannot restore these
privileges (regression-tested).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("REVOKE ALL ON TABLE public.alembic_version FROM nexus_app")
    op.execute("REVOKE ALL ON TABLE public.alembic_version FROM PUBLIC")


def downgrade() -> None:
    # Intentionally a no-op: downgrading must never re-widen privileges on migration state.
    pass
