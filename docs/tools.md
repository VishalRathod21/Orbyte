# Tools (Phase 6)

Agents can call tools from MCP (Model Context Protocol) servers that the operator declared.
Design: [ADR-0045](adr/0045-mcp-tools.md). Agents: [agents.md](agents.md).

## For operators
1. Write a servers file (example: `deploy/mcp/servers.example.toml`) and set
   `NEXUS_MCP_SERVERS_FILE` on the **api**, the **agent-worker** and the **agent-resume-worker**
   (approved calls are sent from the resume worker).
2. List in `read_only_tools` only tools you know have no side effects. Every other allowed tool
   is registered as **requiring approval**: each call waits for a person with `approvals:decide`
   (Phase 7, [ADR-0046](adr/0046-approvals-and-guardrails.md)).
3. Give the api and both agent workers a network route to each server (a compose override). Tokens
   go in `NEXUS_MCP_*` environment variables named by `token_env`; they are never stored, logged or
   returned.
4. Mark a server `external = true` when someone else operates it. Workspaces must then opt in to
   external processing before they can use it, and its URL must be https in staging/production.

## For workspaces
| Step | Call | Permission |
|---|---|---|
| See declared servers | `GET /v1/tools/servers` | `tools:manage` |
| See a server's tools and which can be registered | `GET /v1/tools/servers/{alias}/tools` | `tools:manage` |
| Register a tool | `POST /v1/tools {server, tool}` | `tools:manage` |
| List registered tools (with `usable` and the reason if not) | `GET /v1/tools` | `agents:read` |
| Enable or disable | `PATCH /v1/tools/{id} {enabled}` | `tools:manage` |

An agent uses a tool by naming its `ref` (`tool:<id>`) in `config.tools` (template `tool_loop`).

## What happens on a call
- The model asks for the tool by name with JSON arguments. Nexus checks the arguments against the
  tool's stored schema; invalid arguments are refused and never sent.
- Nexus opens a session with the server, calls the tool and closes the session, within the
  server's timeout and the run's deadline.
- Only text comes back, at most 6,000 characters, with instruction-like sentences withheld. The
  model is told it is untrusted data and not a citable source.
- The run's events record the tool name, whether it failed, how many sentences were withheld and
  how long it took. Not the arguments, not the result.
- **Outcome** (Milestone 2.2): `tool_result` (the tool answered: a result, or an error with
  `is_error`), `tool_refused` (not executed: nothing was sent, or the server refused the
  request), `tool_outcome_unknown` (sent, but no answer confirms what happened: timeout or
  dropped connection after sending, 5xx, unreadable answer). An unknown outcome is never
  reported as refused, and the call is not repeated.

## Approvals and guardrails (Phase 7)
- A call of a tool that requires approval pauses the run (`awaiting_approval`); an approver sees the
  exact arguments and approves or rejects (`/v1/approvals`). The person who started the run cannot
  decide. An approved call runs at most once, with the stored arguments.
- The approval records the call's `outcome` (`succeeded`, `failed`, `refused`, `unknown`). If a
  worker dies while an approved call is in flight, the next worker continues with the recorded
  outcome; if none was recorded, it records `unknown` (event `tool_outcome_unknown`, audit entry
  `agent.tool_outcome_unknown`) and the run tells the user to check the target system. Only for a
  tool the operator lists in `idempotent_tools` does the next worker send the same call again,
  with the same idempotency key, and take the server's answer as the outcome.
- **Operators, `unknown`:** look at the target system (did the page get deleted?), then tell the
  user; never approve the same action again blindly. Declare `idempotent_tools` only for servers
  that really deduplicate by `params._meta["io.nexus/idempotency-key"]`.
- Arguments containing secrets, card numbers or IBANs are refused before any approval or call.

## Not yet
stdio MCP servers. Prompts and resources (MCP
features other than tools). Custom CA bundles for internal https servers.
