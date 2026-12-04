"""Resolving an agent's tools and calling them (Phase 6, ADR-0045).

An agent names tools as ``search_documents`` (built in) or ``tool:<id>`` (a tool the workspace
registered from an operator-declared MCP server). Before a run starts, its tools are resolved
into :class:`ToolSpec` snapshots that travel in the run's checkpoint, so an edit or a removal
while the run executes never changes what it may call.

A registered tool may be used only when **all** of these hold at resolution time: it exists in the
workspace and is enabled; its server is declared in this process's servers file and still allows
it; it is read-only (vouched by the operator) and needs no approval (Phase 7 adds approvals); and,
for an ``external`` server, the workspace has opted in to external processing.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import httpx

from nexus.core.tenancy import AsyncSession
from nexus.modules.documents.screening import screen
from nexus.modules.tools import repository as repo
from nexus.modules.tools.mcp_client import MCPError, open_session
from nexus.modules.tools.schema import InvalidArguments, describe, validate_arguments
from nexus.modules.tools.servers import MCPServer, MCPServers

BUILTIN: Final = "search_documents"
TOOL_REF_RE: Final = re.compile(
    r"^tool:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
MAX_RESULT_CHARS: Final = 6000
SEARCH_SCHEMA: Final = {
    "type": "object",
    "properties": {"query": {"type": "string", "maxLength": 500, "minLength": 1}},
    "required": ["query"],
    "additionalProperties": False,
}


class ToolUnavailable(Exception):  # noqa: N818 - carries the refusal code
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ToolOutcomeUnknown(Exception):  # noqa: N818 - carries the reason, like ToolUnavailable
    """Milestone 2.2: ``tools/call`` was sent but no answer confirms what happened (timeout or
    dropped connection after sending, 5xx, unreadable response). The tool may have run."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ToolSpec:
    ref: str  # "search_documents" or "tool:<id>"
    name: str  # what the model calls it
    description: str
    schema: dict[str, Any]
    server: str | None = None
    tool: str | None = None
    requires_approval: bool = False  # Phase 7: each call waits for a human decision

    @property
    def builtin(self) -> bool:
        return self.server is None

    def line(self) -> str:
        """The model's description of this tool."""
        return f"{self.name}: {self.description} Arguments: {describe(self.schema)}"

    def to_state(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "name": self.name, "description": self.description,
            "schema": self.schema, "server": self.server, "tool": self.tool,
            "requires_approval": self.requires_approval,
        }  # fmt: skip

    @classmethod
    def from_state(cls, data: Mapping[str, Any]) -> ToolSpec:
        return cls(
            ref=data["ref"], name=data["name"], description=data["description"],
            schema=data["schema"], server=data.get("server"), tool=data.get("tool"),
            requires_approval=bool(data.get("requires_approval", False)),
        )  # fmt: skip


SEARCH_SPEC: Final = ToolSpec(
    ref=BUILTIN,
    name=BUILTIN,
    description="search this workspace's documents; returns numbered passages.",
    schema=SEARCH_SCHEMA,
)


def model_name(server: str, tool: str) -> str:
    name = re.sub(r"[^a-z0-9_]", "_", f"{server}_{tool}".lower())
    return name[:64]


def _clean_description(text: str) -> str:
    # Server-provided text reaches the model: one line, bounded, instruction-like parts withheld.
    one_line = " ".join(text.split())[:300]
    return screen(one_line).text if one_line else "no description."


def usable(row: repo.ToolRow, server: MCPServer | None, *, external_ok: bool) -> str | None:
    """Why a registered tool cannot be used now (None: it can)."""
    if not row.enabled:
        return "tool_disabled"
    if server is None or not server.may_register(row.tool_name):
        return "tool_server_not_configured"
    # A read-only tool stays usable only while the operator still vouches for it; a tool with
    # side effects is usable because every call waits for an approval (Phase 7).
    if not row.requires_approval and row.tool_name not in server.read_only_tools:
        return "tool_needs_approval"
    if server.external and not external_ok:
        return "external_tools_not_enabled"
    return None


async def resolve(
    session: AsyncSession,
    refs: Sequence[str],
    servers: MCPServers,
    *,
    external_ok: bool,
    tools_ok: bool = True,
) -> list[ToolSpec]:
    """The specs for an agent's tool references; raises ToolUnavailable."""
    ids = [uuid.UUID(r.removeprefix("tool:")) for r in refs if r != BUILTIN]
    if ids and not tools_ok:  # Phase 9: the workspace switched registered tools off
        raise ToolUnavailable("tools_disabled_by_policy")
    rows = await repo.get_many(session, ids)
    specs: list[ToolSpec] = []
    for ref in refs:
        if ref == BUILTIN:
            specs.append(SEARCH_SPEC)
            continue
        row = rows.get(uuid.UUID(ref.removeprefix("tool:")))
        if row is None:
            raise ToolUnavailable("tool_not_found")
        reason = usable(row, servers.get(row.server_alias), external_ok=external_ok)
        if reason is not None:
            raise ToolUnavailable(reason)
        specs.append(
            ToolSpec(
                ref=ref,
                name=model_name(row.server_alias, row.tool_name),
                description=_clean_description(row.description),
                schema=row.input_schema,
                server=row.server_alias,
                tool=row.tool_name,
                requires_approval=row.requires_approval,
            )
        )
    if len({s.name for s in specs}) != len(specs):
        raise ToolUnavailable("tool_name_collision")
    return specs


@dataclass(frozen=True, slots=True)
class CallOutcome:
    text: str  # screened, bounded: what the model is shown
    is_error: bool
    withheld: int
    truncated: bool


async def call(
    spec: ToolSpec,
    arguments: Any,
    servers: MCPServers,
    client: httpx.AsyncClient,
    *,
    time_left: float,
    idempotency_key: str | None = None,
) -> CallOutcome:
    """Validate and execute one MCP tool call. Raises InvalidArguments, ToolUnavailable (not
    executed: nothing was sent, or the server refused the request) and ToolOutcomeUnknown (sent,
    outcome unconfirmed). ``idempotency_key`` is sent only to tools the operator declared
    idempotent (Milestone 2.2)."""
    assert spec.server is not None  # noqa: S101 - MCP specs only
    assert spec.tool is not None  # noqa: S101
    checked = validate_arguments(spec.schema, arguments)
    server = servers.get(spec.server)
    if server is None:
        raise ToolUnavailable("tool_server_not_configured")
    timeout = max(0.5, min(server.timeout_seconds, time_left))
    key = idempotency_key if server.idempotent(spec.tool) else None
    try:
        session = await open_session(
            server.url, headers=server.headers(), request_timeout=timeout, client=client
        )
    except MCPError as exc:  # before tools/call: nothing was executed
        raise ToolUnavailable(exc.code) from None
    try:
        result = await session.call_tool(
            spec.tool, checked, max_chars=MAX_RESULT_CHARS, idempotency_key=key
        )
    except MCPError as exc:
        if exc.sent:
            raise ToolOutcomeUnknown(exc.code) from None
        raise ToolUnavailable(exc.code) from None
    finally:
        await session.close()
    screened = screen(result.text)
    return CallOutcome(screened.text, result.is_error, screened.withheld, result.truncated)


def new_client() -> httpx.AsyncClient:
    """Outbound client for tool servers: no proxy or certificate settings from the environment,
    no redirects, small pools."""
    return httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=5),
    )


__all__ = ["InvalidArguments"]
