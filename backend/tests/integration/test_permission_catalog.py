"""The Python permission catalog (core/security/permissions.py) must match the database seed."""

from __future__ import annotations

import asyncpg

from nexus.core.security.permissions import (
    ALL_PERMISSIONS,
    API_KEY_ALLOWED_ROLES,
    API_KEY_FORBIDDEN_PERMISSIONS,
    SYSTEM_ROLE_RANKS,
)
from nexus.core.security.principal import Principal


async def test_catalog_matches_seeded_permissions(owner_conn: asyncpg.Connection) -> None:
    seeded = {r["permission"] for r in await owner_conn.fetch(
        "SELECT DISTINCT p.permission FROM role_permissions p "
        "JOIN roles r ON r.id = p.role_id WHERE r.tenant_id IS NULL"
    )}  # fmt: skip
    assert seeded == ALL_PERMISSIONS


async def test_role_ranks_match(owner_conn: asyncpg.Connection) -> None:
    rows = await owner_conn.fetch("SELECT name, rank FROM roles WHERE tenant_id IS NULL")
    assert {r["name"]: r["rank"] for r in rows} == SYSTEM_ROLE_RANKS
    assert set(SYSTEM_ROLE_RANKS) >= API_KEY_ALLOWED_ROLES


async def test_every_allowed_api_key_role_yields_a_valid_principal(
    owner_conn: asyncpg.Connection,
) -> None:
    """Building API-key principals from the real seeded roles never leaks forbidden permissions."""
    import uuid

    for role in sorted(API_KEY_ALLOWED_ROLES):
        perms = {r["permission"] for r in await owner_conn.fetch(
            "SELECT p.permission FROM role_permissions p JOIN roles r ON r.id = p.role_id "
            "WHERE r.tenant_id IS NULL AND r.name = $1", role,
        )}  # fmt: skip
        principal = Principal.for_api_key(
            tenant_id=uuid.uuid4(), api_key_id=uuid.uuid4(), role=role,
            role_rank=SYSTEM_ROLE_RANKS[role], role_permissions=perms,
        )  # fmt: skip
        assert not principal.permissions & API_KEY_FORBIDDEN_PERMISSIONS
        assert principal.permissions == perms - API_KEY_FORBIDDEN_PERMISSIONS
