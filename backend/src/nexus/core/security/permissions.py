"""Permission catalog shared by the principal model and (later) the identity module.

Must stay identical to the system-role seed in migration 0003 (plan §18.4a); an integration test
compares this catalog with the database so the two cannot drift.
"""

from __future__ import annotations

import re
from typing import Final

PERMISSION_PATTERN: Final = re.compile(r"^[a-z_]+:[a-z_]+$")

ALL_PERMISSIONS: Final[frozenset[str]] = frozenset(
    {
        "tenant:read",
        "tenant:update",
        "tenant:transfer_ownership",
        "members:read",
        "members:manage",
        "roles:read",
        "apikeys:manage",
        "audit:read",
        "documents:read",
        "documents:write",
        "chat:use",
        "agents:read",
        "agents:run",
        "agents:manage",
        "approvals:decide",
        "tools:manage",
        "gateway:use",
        "gateway:configure",
        "evals:read",
        "evals:write",
        "billing:read",
        "observability:read",
    }
)

# ADR-0012 / plan §18.7 + U6: an API-key principal can NEVER hold these, whatever its role says.
API_KEY_FORBIDDEN_PERMISSIONS: Final[frozenset[str]] = frozenset(
    {
        "apikeys:manage",
        "members:manage",
        "tenant:update",
        "tenant:transfer_ownership",
        "audit:read",
    }
)

API_KEY_ALLOWED_ROLES: Final[frozenset[str]] = frozenset({"developer", "member", "viewer"})

SYSTEM_ROLE_RANKS: Final[dict[str, int]] = {
    "owner": 100,
    "admin": 80,
    "developer": 60,
    "member": 40,
    "approver": 30,
    "viewer": 10,
}
