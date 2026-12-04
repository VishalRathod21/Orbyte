"""``/v1/tools`` (Phase 6, ADR-0045). User sessions only.

* ``GET /v1/tools/servers``: ``tools:manage``. The operator-declared MCP servers (alias, whether
  external, whether this workspace may use it). Never the URL's credentials or a token.
* ``GET /v1/tools/servers/{alias}/tools``: ``tools:manage``. Asks the server for its tools and
  says which can be registered (allowed, read-only by the operator's word, supported schema).
* ``POST /v1/tools``: ``tools:manage``. Registers one tool; the schema is fetched from the server.
* ``GET /v1/tools``: ``agents:read``. Registered tools, each with ``usable`` and the reason when
  it is not (``tool_disabled``, ``tool_server_not_configured``, ``tool_needs_approval``,
  ``external_tools_not_enabled``). An agent names a tool as ``tool:<id>``.
* ``PATCH /v1/tools/{id}``: ``tools:manage``. Enable or disable.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Final
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from nexus.core.security.principal import Principal
from nexus.modules.identity.deps import MetaDep, require
from nexus.modules.tools.errors import ToolError
from nexus.modules.tools.repository import ToolRow
from nexus.modules.tools.service import ToolService

router = APIRouter(prefix="/v1/tools", tags=["tools"])
_ALIAS: Final = r"^[a-z][a-z0-9-]{0,31}$"
_TOOL: Final = r"^[A-Za-z0-9_.-]{1,64}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerOut(BaseModel):
    alias: str
    host: str  # host only: never the path, credentials or token
    external: bool
    available: bool  # false: external and the workspace has not opted in


class ServerListOut(BaseModel):
    items: list[ServerOut]


class DiscoveredOut(BaseModel):
    name: str
    title: str | None
    description: str
    read_only_hint: bool
    read_only: bool
    allowed: bool
    schema_supported: bool
    registered: bool
    registrable: bool


class DiscoveredListOut(BaseModel):
    items: list[DiscoveredOut]


class RegisterIn(_Strict):
    server: str = Field(pattern=_ALIAS)
    tool: str = Field(pattern=_TOOL)


class ToolPatch(_Strict):
    enabled: bool


class ToolOut(BaseModel):
    id: uuid.UUID
    ref: str  # what an agent's config names: "tool:<id>"
    server: str
    tool: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    requires_approval: bool
    enabled: bool
    usable: bool
    unusable_reason: str | None
    version: int
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class ToolListOut(BaseModel):
    items: list[ToolOut]


def _tool_out(row: ToolRow, reason: str | None) -> ToolOut:
    return ToolOut(
        id=row.id, ref=f"tool:{row.id}", server=row.server_alias, tool=row.tool_name,
        description=row.description, input_schema=row.input_schema, read_only=row.read_only,
        requires_approval=row.requires_approval, enabled=row.enabled, usable=reason is None,
        unusable_reason=reason, version=row.version, created_by=row.created_by,
        created_at=row.created_at, updated_at=row.updated_at,
    )  # fmt: skip


def get_tools(request: Request) -> ToolService:
    service: ToolService = request.app.state.tools
    return service


ToolsDep = Annotated[ToolService, Depends(get_tools)]
Manager = Annotated[Principal, Depends(require("tools:manage"))]
Reader = Annotated[Principal, Depends(require("agents:read"))]


@router.get("/servers", response_model=ServerListOut)
async def list_servers(principal: Manager, tools: ToolsDep) -> ServerListOut:
    rows = await tools.list_servers(principal)
    return ServerListOut(
        items=[
            ServerOut(alias=s.alias, host=urlsplit(s.url).hostname or "", external=s.external,
                      available=ok)
            for s, ok in rows
        ]
    )  # fmt: skip


@router.get("/servers/{alias}/tools", response_model=DiscoveredListOut)
async def discover(alias: str, principal: Manager, tools: ToolsDep) -> DiscoveredListOut:
    if not re.match(_ALIAS, alias):
        raise ToolError("Invalid server name", code="tool_server_not_found")
    found = await tools.discover(principal, alias)
    return DiscoveredListOut(
        items=[
            DiscoveredOut(
                name=t.name, title=t.title, description=t.description,
                read_only_hint=t.read_only_hint, read_only=t.read_only, allowed=t.allowed,
                schema_supported=t.schema_supported, registered=t.registered,
                registrable=t.registrable,
            )
            for t in found
        ]
    )  # fmt: skip


@router.post("", response_model=ToolOut, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterIn, principal: Manager, tools: ToolsDep, meta: MetaDep) -> ToolOut:
    row = await tools.register(principal, body.server, body.tool, meta=meta)
    return _tool_out(row, None)


@router.get("", response_model=ToolListOut)
async def list_tools(principal: Reader, tools: ToolsDep) -> ToolListOut:
    return ToolListOut(items=[_tool_out(r, why) for r, why in await tools.list_tools(principal)])


@router.patch("/{tool_id}", response_model=ToolOut)
async def update(
    tool_id: uuid.UUID, body: ToolPatch, principal: Manager, tools: ToolsDep, meta: MetaDep
) -> ToolOut:
    row, reason = await tools.set_enabled(principal, tool_id, enabled=body.enabled, meta=meta)
    return _tool_out(row, reason)


async def _tool_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, ToolError) else ToolError()
    body = {
        "type": "about:blank", "title": err.title, "status": err.status, "detail": err.message,
        "code": err.code,
    }  # fmt: skip
    return JSONResponse(body, status_code=err.status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(ToolError, _tool_error)
