"""Tools: browse operator-declared MCP servers, register their tools, enable or disable them
(Phase 6, ADR-0045).

``tools:manage`` (owners, admins, developers) registers and changes tools; ``agents:read`` lists
them (to build agents). User sessions only. A workspace never supplies a URL or a schema: the
server comes from the operator's file and the schema is fetched from it at registration.

A tool is **read-only** only when the operator vouches for it in the server's ``read_only_tools``
(the server's own ``readOnlyHint`` is shown but never trusted alone). Every other tool is
registered as **requiring approval** (Phase 7): each call waits for a human decision.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from nexus.core.logging import get_logger
from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantDatabase
from nexus.modules.admin.overview import policy_enabled
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.gateway import usage as gateway_usage
from nexus.modules.gateway.service import EXTERNAL_INFERENCE_SETTING
from nexus.modules.tools import repository as repo
from nexus.modules.tools.errors import (
    ExternalToolsNotEnabledError,
    ToolAlreadyRegisteredError,
    ToolError,
    ToolNotFoundError,
    ToolsDisabledByPolicyError,
    ToolServerError,
    ToolServerNotFoundError,
    UnsupportedToolSchemaError,
    UserSessionRequiredError,
)
from nexus.modules.tools.mcp_client import MCPError, RemoteTool, open_session
from nexus.modules.tools.registry import usable
from nexus.modules.tools.schema import UnsupportedSchema, normalize_schema
from nexus.modules.tools.servers import MCPServer, MCPServers

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DiscoveredTool:
    name: str
    title: str | None
    description: str
    read_only_hint: bool  # the server's claim
    read_only: bool  # vouched by the operator: what Nexus relies on
    allowed: bool  # the operator allows registering it
    schema_supported: bool
    registered: bool

    @property
    def registrable(self) -> bool:
        return self.allowed and self.schema_supported and not self.registered


class ToolService:
    def __init__(
        self,
        db: TenantDatabase,
        audit: AuditService,
        servers: MCPServers,
        client: httpx.AsyncClient,
    ) -> None:
        self.db = db
        self.audit = audit
        self.servers = servers
        self.client = client

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _user(principal: Principal) -> uuid.UUID:
        if principal.user_id is None:
            raise UserSessionRequiredError()
        return principal.user_id

    async def external_enabled(self, principal: Principal) -> bool:
        async with self.db.scoped(principal.tenant_context()) as session:
            settings = await gateway_usage.tenant_settings(session)
        return settings.get(EXTERNAL_INFERENCE_SETTING) is True

    async def _server(self, principal: Principal, alias: str) -> MCPServer:
        async with self.db.scoped(principal.tenant_context()) as session:
            settings = await gateway_usage.tenant_settings(session)
        if not policy_enabled(settings, "tools_enabled"):  # Phase 9 workspace policy
            raise ToolsDisabledByPolicyError()
        server = self.servers.get(alias)
        if server is None:
            raise ToolServerNotFoundError()
        # Asking an external server for its tool list already tells it the workspace exists.
        if server.external and not await self.external_enabled(principal):
            raise ExternalToolsNotEnabledError()
        return server

    async def _remote_tools(self, server: MCPServer) -> list[RemoteTool]:
        try:
            session = await open_session(
                server.url, headers=server.headers(), request_timeout=server.timeout_seconds,
                client=self.client,
            )  # fmt: skip
            try:
                return await session.list_tools()
            finally:
                await session.close()
        except MCPError as exc:
            log.warning("tool_server_failed", server=server.alias, code=exc.code)
            raise ToolServerError(code=exc.code) from None

    async def _audit(  # noqa: PLR0917 - the event's parts
        self, session: Any, principal: Principal, action: str, tool_id: uuid.UUID,
        meta: RequestMeta, details: dict[str, Any],
    ) -> None:  # fmt: skip
        await self.audit.record(
            session,
            tenant_id=principal.tenant_id,
            meta=meta,
            event=AuditEvent(
                action, "success", principal.actor_type.value, actor_id=principal.actor_id,
                session_id=principal.session_id, resource_type="tool",
                resource_id=str(tool_id), details=details,
            ),
        )  # fmt: skip

    # ------------------------------------------------------------------ servers

    async def list_servers(self, principal: Principal) -> list[tuple[MCPServer, bool]]:
        """Each declared server and whether this workspace may use it."""
        self._user(principal)
        external_ok = await self.external_enabled(principal)
        return [(s, external_ok or not s.external) for s in self.servers.servers]

    async def discover(self, principal: Principal, alias: str) -> list[DiscoveredTool]:
        self._user(principal)
        server = await self._server(principal, alias)
        remote = await self._remote_tools(server)
        async with self.db.scoped(principal.tenant_context()) as session:
            registered = {
                t.tool_name for t in await repo.list_tools(session) if t.server_alias == alias
            }
        found = []
        for tool in remote:
            try:
                normalize_schema(tool.input_schema)
                supported = True
            except UnsupportedSchema:
                supported = False
            found.append(
                DiscoveredTool(
                    name=tool.name, title=tool.title, description=tool.description[:500],
                    read_only_hint=tool.read_only, read_only=tool.name in server.read_only_tools,
                    allowed=server.may_register(tool.name), schema_supported=supported,
                    registered=tool.name in registered,
                )
            )  # fmt: skip
        return found

    # ------------------------------------------------------------------ tools

    async def register(
        self, principal: Principal, alias: str, tool_name: str, *, meta: RequestMeta
    ) -> repo.ToolRow:
        user = self._user(principal)
        server = await self._server(principal, alias)
        if not server.may_register(tool_name):
            raise ToolNotFoundError("The server does not offer this tool to Nexus")
        remote = next((t for t in await self._remote_tools(server) if t.name == tool_name), None)
        if remote is None:
            raise ToolNotFoundError("The server does not offer this tool")
        read_only = tool_name in server.read_only_tools
        try:
            schema = normalize_schema(remote.input_schema)
        except UnsupportedSchema as exc:
            raise UnsupportedToolSchemaError(f"Unsupported argument schema: {exc}") from None
        async with self.db.scoped(principal.tenant_context()) as session:
            try:
                row = await repo.insert(
                    session, server=alias, tool=tool_name,
                    description=" ".join(remote.description.split())[:2000], schema=schema,
                    read_only=read_only, requires_approval=not read_only, created_by=user,
                )  # fmt: skip
            except repo.AlreadyRegistered:
                raise ToolAlreadyRegisteredError() from None
            await self._audit(
                session, principal, "tool.registered", row.id, meta,
                {"server": alias, "tool": tool_name, "external": server.external,
                 "requires_approval": not read_only},
            )  # fmt: skip
        return row

    async def list_tools(self, principal: Principal) -> list[tuple[repo.ToolRow, str | None]]:
        """Registered tools and, for each, why it cannot be used now (None: usable)."""
        self._user(principal)
        external_ok = await self.external_enabled(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            rows = await repo.list_tools(session)
            tools_ok = policy_enabled(await gateway_usage.tenant_settings(session), "tools_enabled")
        if not tools_ok:
            return [(r, "tools_disabled_by_policy") for r in rows]
        return [
            (r, usable(r, self.servers.get(r.server_alias), external_ok=external_ok)) for r in rows
        ]

    async def set_enabled(
        self, principal: Principal, tool_id: uuid.UUID, *, enabled: bool, meta: RequestMeta
    ) -> tuple[repo.ToolRow, str | None]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            current = (await repo.get_many(session, [tool_id])).get(tool_id)
            if current is None:
                raise ToolNotFoundError()
            row = await repo.update(
                session, tool_id, enabled=enabled, description=current.description,
                schema=current.input_schema,
            )  # fmt: skip
            assert row is not None  # noqa: S101 - read in the same transaction
            await self._audit(
                session, principal, "tool.updated", tool_id, meta, {"enabled": enabled}
            )
        external_ok = await self.external_enabled(principal)
        return row, usable(row, self.servers.get(row.server_alias), external_ok=external_ok)


__all__ = ["DiscoveredTool", "ToolError", "ToolService"]
