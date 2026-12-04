"""The retention purge role's database gateway (Milestone 4.1).

The retention worker and the ``nexus retention`` CLI reach PostgreSQL only through this module, as
``nexus_purge``: a login role with no table privileges at all, only EXECUTE on the purge functions
of migration 0028 (SECURITY DEFINER, owned by ``nexus_retention``). Those functions re-check every
eligibility and legal-hold rule themselves, so this connection can't purge anything the policy
doesn't allow, whatever the caller asks.

The gateway is an ordinary :class:`TenantDatabase` (every statement inside a tenant scope; RLS keyed
on the transaction's tenant) over a separate engine. Before first use it verifies that it really is
``nexus_purge`` and nothing more: a misconfigured URL (say, the owner or app role) is refused rather
than used with more privilege than the purge needs.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from nexus.core.config import ConfigurationError, Settings
from nexus.core.tenancy import ActorType, SystemPurpose, TenantContext, TenantDatabase

PURGE_ROLE: Final = "nexus_purge"
# The platform context: no workspace has the nil id (tenant-less audit rows, user erasure).
PLATFORM_TENANT: Final = uuid.UUID(int=0)

_IDENTITY = text(
    "SELECT current_user AS role, r.rolsuper, r.rolbypassrls, r.rolinherit, "
    "(SELECT count(*) FROM pg_catalog.pg_auth_members AS m WHERE m.member = r.oid) AS memberships "
    "FROM pg_catalog.pg_roles AS r WHERE r.rolname = current_user"
)


class PurgeRoleError(ConfigurationError):
    """The purge connection is not the least-privilege purge role."""


def purge_context(tenant_id: uuid.UUID) -> TenantContext:
    return TenantContext(
        tenant_id=tenant_id, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_RETENTION_PURGE
    )


def platform_context() -> TenantContext:
    return purge_context(PLATFORM_TENANT)


class PurgeDatabase(TenantDatabase):
    """A :class:`TenantDatabase` that has proven it is ``nexus_purge`` (see :meth:`verify`)."""

    _verified: bool = False

    async def verify(self) -> None:
        if self._verified:
            return
        async with self.scoped(platform_context()) as session:
            row = (await session.execute(_IDENTITY)).one()
        if row.role != PURGE_ROLE:
            raise PurgeRoleError(
                f"NEXUS_PURGE_DATABASE_URL must connect as {PURGE_ROLE}, not {row.role}"
            )
        if row.rolsuper or row.rolbypassrls or row.rolinherit or row.memberships:
            raise PurgeRoleError(f"{PURGE_ROLE} has unsafe attributes or memberships")
        self._verified = True

    async def dispose(self) -> None:
        await self.engine.dispose()


def create_purge_database(settings: Settings, *, url: str | None = None) -> PurgeDatabase:
    dsn = url or (
        settings.purge_database_url.get_secret_value() if settings.purge_database_url else None
    )
    if not dsn:
        raise ConfigurationError(
            "NEXUS_PURGE_DATABASE_URL is required for retention (the nexus_purge role)"
        )
    engine = create_async_engine(
        dsn,
        pool_size=2,
        max_overflow=2,
        pool_pre_ping=True,
        connect_args={
            "server_settings": {"application_name": f"{settings.service_name}-retention"}
        },
    )
    return PurgeDatabase(engine)
