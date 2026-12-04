# ADR-0045: Tools from operator-declared MCP servers, read-only until approvals exist

- **Status:** Accepted (Phase 6, MCP and tools)
- **Date:** 2026-11-28
- **Narrows:** the implementation plan's tool layer (MCP SDK client, tool registry). The MCP SDK is
  not installed; downloading it needs the owner's approval. This ADR implements the small part of
  the protocol Nexus needs on httpx, which is already a dependency.

## Context
Agents (ADR-0044) can search the workspace's documents. Workspaces also want them to use other
systems (a wiki, a ticket tracker) that expose tools through the Model Context Protocol. A tool
call sends data derived from questions and documents to another server and brings back text a
model will read: it is both an egress path and an injection path. Tools with side effects must
never run without a human decision, and the approval step is Phase 7.

## Decision
1. **Servers are declared by the operator** in `NEXUS_MCP_SERVERS_FILE` (TOML: alias, URL,
   `external`, optional bearer token from a `NEXUS_MCP_*` environment variable, timeout,
   `read_only_tools`, `allowed_tools`). A workspace never supplies a URL, so tools cannot reach
   arbitrary hosts. URLs have no credentials, query or fragment; an external server must use
   https when deployed. A bad file fails startup.
2. **Registration** (`tools:manage`): the workspace picks a tool from a declared server; Nexus
   fetches its description and schema from the server (never from the client), normalizes the
   schema to a small supported subset (`additionalProperties: false` always) and refuses anything
   else. Phase 6 registers **read-only tools only**, and read-only means the **operator vouched**
   for the tool (`read_only_tools`); the server's own `readOnlyHint` is shown but never relied on.
3. **Database invariant** (migration 0024): `CHECK (read_only OR requires_approval)`, so a side-
   effecting tool can never be stored as callable without approval. Identity, server, tool name
   and both safety flags are immutable (trigger); only the description, schema and `enabled`
   change. RLS confines tools to the tenant; nothing can be deleted.
4. **External processing.** Using a server marked `external` needs the workspace's existing
   external-processing opt-in (`external_inference_enabled`), checked before Nexus even asks that
   server for its tool list, when an agent is saved, when a run starts and when a run is claimed.
5. **Agents** name tools as `tool:<id>`. At claim time the run's tools are resolved (exists,
   enabled, server still declared and allowing it, read-only, opt-in) and snapshotted in the
   checkpoint. Each call: the model's arguments are validated against the stored schema before
   anything is sent; the call has a deadline (the server's timeout, never past the run's); the
   result is text only, at most 6,000 characters, passed through the same instruction screening
   as documents, and labelled to the model as untrusted data that cannot be cited. Events record
   the tool name and counts, never arguments or results.
6. **The client** (`modules/tools/mcp_client.py`): Streamable HTTP, protocol 2025-06-18,
   `initialize` / `tools/list` / `tools/call`, JSON or SSE responses, a session per call; no
   redirects, no proxy or certificate settings from the environment, 1 MB response cap.

## Consequences
- No new dependency or image. No server is contacted unless an operator declares one.
- Tool results are not `[S#]` sources: an answer built only on a tool result has no citations.
- The agent-worker and the api need network access to declared servers; the compose files do not
  add any (an operator's override does).

## Open decisions
- Side-effecting tools with per-call approval (Phase 7 lifts the read-only restriction in the
  service; the database invariant already requires approval for them).
- MCP SDK adoption (download approval); stdio servers are not supported.
- Custom CA bundles for internal https tool servers (the client ignores `SSL_CERT_FILE`).
