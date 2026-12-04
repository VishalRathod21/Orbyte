"""ORM declarative base and shared column helpers (safe for modules to import).

Modules define their models on :class:`Base`. They never import ``nexus.core.db`` (engine /
connection plumbing); all database access goes through ``nexus.core.tenancy``.
"""

from __future__ import annotations

import uuid

import uuid_utils.compat as uuid_compat
from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Deterministic constraint names so Alembic autogenerate produces stable, reviewable migrations.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def new_uuid7() -> uuid.UUID:
    """Time-ordered UUIDv7 (index-friendly primary keys), as a standard ``uuid.UUID``."""
    return uuid_compat.uuid7()
