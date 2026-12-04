"""Operator-declared MCP servers (``NEXUS_MCP_SERVERS_FILE``), Phase 6.

A workspace can register tools only from servers the operator declared here: a workspace never
types a URL, so tool calls cannot be pointed at arbitrary hosts (no SSRF through tools) and every
destination is reviewed by whoever runs the deployment.

```toml
[[servers]]
alias = "wiki"                      # lowercase, unique
url = "http://mcp-wiki:8080/mcp"    # http(s); no credentials, query or fragment
external = false                    # true: operated outside this deployment (needs the
                                    # workspace's external processing opt-in)
token_env = "NEXUS_MCP_WIKI_TOKEN"  # optional: bearer token read from this environment variable
timeout_seconds = 20                # 1-120 per call
read_only_tools = ["search"]        # optional: tools the OPERATOR vouches are read-only
allowed_tools = ["search", "page"]  # optional: only these may be registered
idempotent_tools = ["page"]         # optional (Milestone 2.2): tools the OPERATOR vouches
                                    # deduplicate calls by the idempotency key Nexus sends
```

``idempotent_tools``: for an approved call of such a tool, Nexus sends the approval's id as an
idempotency key (``params._meta["io.nexus/idempotency-key"]`` of the MCP ``tools/call``). If the
worker dies after claiming the call, the next executor sends the same call with the same key and
expects the server to return the first call's result instead of executing it again. Declare a
tool here only if its server really does that: for every other tool, an interrupted approved
call is never sent again and its outcome is recorded as unknown.

In staging and production an ``external`` server must use ``https``. The token is read from the
environment once, at start, and is never logged, stored or returned by the API.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from nexus.modules.gateway.catalog import ConfigFileError, read_toml

_ALIAS_RE: Final = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_ENV_RE: Final = re.compile(r"^NEXUS_MCP_[A-Z0-9_]{1,64}$")
_TOOL_RE: Final = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_SERVERS: Final = 20
_KEYS: Final = frozenset(
    {"alias", "url", "external", "token_env", "timeout_seconds", "read_only_tools",
     "allowed_tools", "idempotent_tools"}
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class MCPServer:
    alias: str
    url: str
    external: bool
    timeout_seconds: float
    read_only_tools: frozenset[str]
    allowed_tools: frozenset[str] | None
    token: str | None  # never logged or returned
    idempotent_tools: frozenset[str] = frozenset()  # Milestone 2.2, operator-vouched

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def may_register(self, tool: str) -> bool:
        return self.allowed_tools is None or tool in self.allowed_tools

    def idempotent(self, tool: str) -> bool:
        return tool in self.idempotent_tools


@dataclass(frozen=True, slots=True)
class MCPServers:
    servers: tuple[MCPServer, ...] = ()

    def get(self, alias: str) -> MCPServer | None:
        return next((s for s in self.servers if s.alias == alias), None)


def _tools(value: Any, where: str, problems: list[str]) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(t, str) and _TOOL_RE.match(t) for t in value
    ):
        problems.append(f"{where}: must be a list of tool names")
        return frozenset()
    return frozenset(value)


def _server(
    entry: Mapping[str, Any], index: int, *, deployed: bool, env: Mapping[str, str],
    problems: list[str],
) -> MCPServer | None:  # fmt: skip
    where = f"servers[{index}]"
    unknown = set(entry) - _KEYS
    if unknown:
        problems.append(f"{where}: unknown keys {sorted(unknown)}")
    alias = entry.get("alias")
    if not isinstance(alias, str) or not _ALIAS_RE.match(alias):
        problems.append(f"{where}.alias: lowercase letters, digits and '-', at most 32")
        return None
    external = entry.get("external", False)
    if not isinstance(external, bool):
        problems.append(f"{where}.external: true or false")
    url = entry.get("url")
    parts = urlsplit(url) if isinstance(url, str) else None
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        problems.append(f"{where}.url: an http(s) URL without credentials, query or fragment")
        return None
    if deployed and external and parts.scheme != "https":
        problems.append(f"{where}.url: an external server must use https when deployed")
    timeout = entry.get("timeout_seconds", 20)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not 1 <= timeout <= 120:
        problems.append(f"{where}.timeout_seconds: 1 to 120")
        timeout = 20
    token: str | None = None
    token_env = entry.get("token_env")
    if token_env is not None:
        if not isinstance(token_env, str) or not _ENV_RE.match(token_env):
            problems.append(f"{where}.token_env: an environment variable named NEXUS_MCP_...")
        elif not env.get(token_env):
            problems.append(f"{where}.token_env: {token_env} is not set")
        else:
            token = env[token_env]
    read_only = _tools(entry.get("read_only_tools"), f"{where}.read_only_tools", problems)
    allowed = _tools(entry.get("allowed_tools"), f"{where}.allowed_tools", problems)
    idempotent = _tools(entry.get("idempotent_tools"), f"{where}.idempotent_tools", problems)
    return MCPServer(
        alias=alias, url=str(url), external=bool(external), timeout_seconds=float(timeout),
        read_only_tools=read_only or frozenset(), allowed_tools=allowed, token=token,
        idempotent_tools=idempotent or frozenset(),
    )  # fmt: skip


def parse_servers(
    data: Mapping[str, Any], *, source: str, deployed: bool, env: Mapping[str, str] | None = None
) -> MCPServers:
    env = os.environ if env is None else env
    problems: list[str] = []
    if set(data) - {"servers"}:
        problems.append(f"unknown top-level keys {sorted(set(data) - {'servers'})}")
    entries = data.get("servers", [])
    if not isinstance(entries, list) or len(entries) > MAX_SERVERS:
        raise ConfigFileError(source, [f"'servers' must be a list of at most {MAX_SERVERS}"])
    servers: list[MCPServer] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            problems.append(f"servers[{index}]: must be a table")
            continue
        server = _server(entry, index, deployed=deployed, env=env, problems=problems)
        if server is not None:
            if any(s.alias == server.alias for s in servers):
                problems.append(f"servers[{index}].alias: {server.alias!r} is declared twice")
            servers.append(server)
    if problems:
        raise ConfigFileError(source, problems)
    return MCPServers(tuple(servers))


def load_servers_file(path: Path | None, *, deployed: bool) -> MCPServers:
    if path is None:
        return MCPServers()
    return parse_servers(read_toml(path), source=str(path), deployed=deployed)
