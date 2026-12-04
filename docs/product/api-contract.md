# Backend-to-frontend API contract (G2.14)

**Source of truth:** the running backend's OpenAPI document (`create_app().openapi()`, extracted
2026-11-26) and the route code. Nothing here is invented: an endpoint not in this table does not
exist. A capability the frontend needs but the backend lacks is listed under
[Backend gaps](#backend-gaps-dependencies-for-future-milestones) with an ID (`BD-n`), and the
screen specs refer to those IDs.

## Conventions every call shares

- **Base path.** `/v1`, same origin as the frontend. The API has no CORS configuration, and the
  refresh cookie is `SameSite=Strict` on `/v1/auth`, so the SPA must be served from the API's
  origin through a reverse proxy (see [frontend-architecture.md](frontend-architecture.md)).
- **Authentication.**
  - **Session:** `Authorization: Bearer <access_token>`. The access token is an EdDSA JWT,
    15 min by default; `expires_in` in seconds is returned with it.
  - **API keys** (`X-API-Key`) are for integrations, never the browser. Sending both headers
    gives 400.
- **Refresh and logout.** They use the HttpOnly refresh cookie (`__Secure-nexus_refresh`, path
  `/v1/auth`), plus the header `X-CSRF-Token` taken from the JS-readable cookie `__Host-nexus_csrf`
  or from the last session response. In development without TLS the names are `nexus_refresh` and
  `nexus_csrf`.
  - **Refresh rotates the refresh token. Presenting an old one revokes the whole session.** The
    client must therefore run exactly one refresh at a time across all tabs.
- **Errors.** `application/problem+json` (RFC 9457): `{type, title, status, detail, code?}`.
  - Gateway, RAG and documents errors carry a stable `code`. Identity errors carry only
    `title`/`detail`, so the frontend maps those by HTTP status.
  - 422 validation errors are problem+json too:
    `{type, title, status: 422, detail: "Request validation failed", errors: [{loc, msg, type}]}`
    (`nexus/api/errors.py`).
    - **G2.15 correction:** this table said `{detail: [{loc, msg, type}]}`, which is FastAPI's
      default and is still what the OpenAPI document advertises (`HTTPValidationError`). The
      running API sends `errors[]`, and the frontend accepts both.
  - `EmailStr` fields (signup, invitations) reject special-use domains such as `.test`, `.local`
    and `.invalid` with a 422.
- **Request ID.** Every response carries `X-Request-ID`. Show it in error details ("Reference:
  …") so support can find the log line. Never show more.
- **Pagination.** Cursor-based: `limit` (1–100, default 50) and an opaque `cursor`; responses
  carry `next_cursor` (null on the last page). Exception: bulk re-index uses `after` and
  `next_after` (UUID keyset).
- **Retry-After.** It is sent with 429 and 503 (gateway, quality limits, rate limits). Honour it.
- **Rate limits.**
  - Login: per IP and per (email, IP), with progressive delays (429).
  - Signup: 5 per hour per IP.
  - If Redis is down, auth returns 503 (fail closed).
- **Not available anywhere:** streaming, WebSockets, Server-Sent Events and idempotency keys. Every
  call is a single request and response (see BD-2).

## Permissions (seeded system roles, migration 0003)

| Permission | owner | admin | developer | member | approver | viewer |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| `tenant:read`, `members:read`, `roles:read`, `documents:read`, `chat:use` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `documents:write` | ✓ | ✓ | ✓ | ✓ | – | – |
| `gateway:use` | ✓ | ✓ | ✓ | ✓ | – | – |
| `apikeys:manage` | ✓ | ✓ | ✓ | – | – | – |
| `tenant:update`, `members:manage`, `audit:read` | ✓ | ✓ | – | – | – | – |
| `tenant:transfer_ownership` | ✓ | – | – | – | – | – |

- `GET /v1/me` returns the caller's effective `permissions` list. **The UI gates on that list,
  never on role names.**
- Other seeded permissions (`agents:*`, `approvals:decide`, `tools:manage`, `gateway:configure`,
  `evals:*`, `billing:read`, `observability:read`) have **no API yet**.
- Authorization is enforced by the backend on every call. UI gating is only a convenience.

## Endpoint map

### Authentication and session (Auth screens, app shell)

| Feature | Method and path | Auth | Request | Response | Errors and notes |
|---|---|---|---|---|---|
| Log in | `POST /v1/auth/login` | public | `LoginRequest {email (3–320), password (1–1024), tenant_slug?}` | 200 `SessionResponse {access_token, token_type:"Bearer", expires_in, csrf_token, user{id,email,full_name}, tenant{id,slug,name,role}, tenants[]}`; sets both cookies | 401 "Invalid credentials" (always generic); 429 with `Retry-After`; 503 (auth unavailable). `tenant_slug` selects the workspace when the user belongs to several. |
| Register (new workspace) | `POST /v1/auth/signup` | public | `SignupRequest {email, password, full_name? (≤200), organization_name (1–200), organization_slug (^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$)}` | 201 `SessionResponse` | **404 when signup is disabled** (`NEXUS_SIGNUP_ENABLED`, off by default); 409 duplicate slug or email; 422 policy (password rules, reserved slug); 429 (5/h/IP). The frontend can't know in advance whether signup is enabled (BD-6). |
| Refresh | `POST /v1/auth/refresh` | refresh cookie + `X-CSRF-Token` | – | 200 `RefreshResponse {access_token, expires_in, csrf_token}` | 401: session gone, so go to login. 403: CSRF failed. Reuse of an old cookie revokes the session. Single-flight across tabs. |
| Log out | `POST /v1/auth/logout` | refresh cookie + CSRF | – | 204 | Clear all in-memory state and the query cache. |
| Switch workspace | `POST /v1/auth/switch-tenant` | user session | `{tenant_id}` | 200 `SessionResponse` (new session; **old session revoked**) | 404 if not a member. Drop the whole query cache. |
| Current user | `GET /v1/me` | user session | – | 200 `MeResponse {user, tenant, role, permissions[], tenants[]}` | Source for the workspace switcher and permission gating. |
| Change password | `POST /v1/me/password` | user session | `{current_password, new_password}` | 204 | 401 wrong current password; 422 policy. **Revokes all other sessions in every workspace.** |
| Accept invitation | `POST /v1/invitations/accept` | public | `{token (≤64), password, full_name?}` | 200 `SessionResponse` | 400 "Invalid or expired invitation". Token comes from the invite link (out of band; there is no email sending, see BD-7). |
| Forgot password | – | – | – | – | **No API.** Operators reset with `nexus users reset-password` (BD-5). |

### Workspace, members, invitations, API keys (Settings)

| Feature | Method and path | Permission | Request | Response | Notes |
|---|---|---|---|---|---|
| Workspace detail | `GET /v1/tenant` | `tenant:read` | – | `TenantDetail {id, slug, name, plan, status, settings{}, created_at, updated_at}` | `settings` holds the opt-ins `quality_models_enabled` and `external_inference_enabled`. |
| Update workspace | `PATCH /v1/tenant` | `tenant:update`, session only | `{name? (1–200), settings?}` | `TenantDetail` | **`settings` replaces the whole object**: GET, merge, then PATCH, and warn about concurrent edits (no ETag, BD-8). Only the JSON value `true` opts in. Credential-like keys are refused (422). Audited (`tenant.updated`, key names only). |
| Members | `GET /v1/members?status&limit&cursor` | `members:read` | – | `MemberPage {items: MemberOut {membership_id, user{id,email,full_name}, role, status, created_at}}` | |
| Change role | `PATCH /v1/members/{membership_id}` | `members:manage`, session | `{role}` | `MemberOut` | 403/409: no self change, rank ceiling, last owner. |
| Remove member | `DELETE /v1/members/{membership_id}` | `members:manage`, session | – | 204 | Same invariants. |
| Roles | `GET /v1/roles` | `roles:read` | – | `RoleOut[] {id, name, description, rank, permissions[]}` | Use for role pickers (offer only ranks ≤ your own). |
| Invite | `POST /v1/invitations` | `members:manage`, session | `{email, role}` | 201 `InvitationCreated {invitation, token}` | **The raw token is shown once.** The UI builds the accept link and shows it with a copy button. |
| Invitations | `GET /v1/invitations?status&limit&cursor` | `members:manage` | – | `InvitationPage {items: InvitationOut {id, email, role, status, invited_by, created_at, expires_at, accepted_at, revoked_at}}` | |
| Revoke invitation | `DELETE /v1/invitations/{id}` | `members:manage` | – | 204 | |
| API keys | `GET /v1/api-keys?status&limit&cursor` | `apikeys:manage`, session | – | `ApiKeyPage {items: ApiKeyOut {id, name, prefix, role, status, created_by, created_at, expires_at, last_used_at, revoked_at}}` | |
| Create key | `POST /v1/api-keys` | `apikeys:manage`, session | `{name (1–100), role, expires_at?}` | 201 `ApiKeyCreated {api_key, secret}` | **The secret is shown once**, never stored by the UI. A key can't exceed its creator's rank or hold `tenant:update`. |
| Revoke key | `DELETE /v1/api-keys/{key_id}` | `apikeys:manage`, session | – | 204 | Final; it can't be reactivated. |
| Audit log | `GET /v1/audit-log?action&actor_id&outcome&resource_type&resource_id&from&to&limit&cursor` | `audit:read`, session | – | `AuditPageOut {items: AuditEntryOut {id, created_at, actor_type, actor_id, session_id, action, resource_type, resource_id, outcome, request_id, ip, user_agent, details{}}}` | Activity screen (owners and admins). `details` contains no secrets by design (key names, counts, levels). |

### Knowledge Base (documents)

| Feature | Method and path | Permission | Request | Response | Errors and notes |
|---|---|---|---|---|---|
| Upload | `POST /v1/documents?filename=<name>` | `documents:write` (session or key) | **Raw body** (not multipart), `Content-Type: text/plain` or `text/markdown` (optionally `; charset=utf-8`) | 201 `DocumentOut` (ingestion `pending`) | 413 `document_too_large` (>10 MiB, stopped while streaming); 415 `unsupported_content_type`; 422 `invalid_filename` (extension must match the type: `.txt`, `.md`, `.markdown`), `empty_document`, `invalid_content` (not UTF-8, NUL byte); 503 `storage_unavailable`. One file per request, so the UI queues multiple files client-side. Upload progress needs XHR `upload.onprogress` (fetch has no upload progress). |
| List | `GET /v1/documents?limit&cursor&trust` | `documents:read` | `trust` ∈ `clean, flagged, approved, quarantined, unscreened` | `DocumentPageOut {items: DocumentOut[], next_cursor}` | Newest first. **No search or sort by name, status or type** (BD-9). |
| Detail | `GET /v1/documents/{id}` | `documents:read` | – | `DocumentOut {id, filename, content_type, size_bytes, content_sha256, created_by_type, created_by, created_at, ingestion{status, attempts, chunk_count, error_code, updated_at}?, trust{level, screening_version, screened_by, instruction_findings, flagged_chunks, superseded, screened_at, reviewed_at}?}` | 404 `document_not_found` (also for another workspace's or a deleted document). **There is no content or preview endpoint** (BD-3). |
| Delete | `DELETE /v1/documents/{id}` | `documents:write` | – | 204 | Soft delete; it disappears from retrieval immediately, and vectors are removed asynchronously. |
| Retry ingestion | `POST /v1/documents/{id}/ingestion` | `documents:write` | – | 202 `DocumentOut` | 409 `ingestion_not_retryable` (running, ready or cancelled). Shown for `failed` or a stale `processing`. |
| Index status | `GET /v1/documents/{id}/index-status` | `documents:read` | – | `IndexStatusOut {document_id, ingestion_status, chunk_count, indexed_points, state, embedding_model}`; `state` ∈ `complete, partial, missing, excess, not_indexed, unavailable` | Counts only. |
| Re-index one | `POST /v1/documents/{id}/reindex` | `documents:write` | – | 202 `ReindexOut {document_id, queued}` | 409 `reindex_not_allowed` (not `ready`). `queued:false` means the broker refused it; offer a retry. Asynchronous: poll index-status. |
| Re-index workspace | `POST /v1/documents/reindex` | `tenant:update`, session | `BulkReindexIn {only_incomplete=true, after?, limit 1–500 (200)}` | 202 `BulkReindexOut {considered, queued, already_complete, unknown, publish_failed, next_after}` | Loop on `next_after` until null. Admin action. |
| Trust review | `POST /v1/documents/{id}/trust` | `tenant:update`, session | `{decision: "approve" \| "quarantine"}` | 200 `DocumentOut` | 409 `trust_transition_not_allowed`, `document_not_screened`; 404. Allowed: approve flagged or quarantined; quarantine clean, flagged or approved. Audited. |

**Status polling.** Ingestion is asynchronous and there are no push events. Poll `GET /v1/documents/{id}` (or the list) while any visible document is `pending` or `processing`: every 2 s for 30 s, then every 5 s, stopping when it is `ready`, `failed` or `cancelled`. Re-index completes when `index-status.state` becomes `complete`.

### Ask and chat (RAG, gateway)

| Feature | Method and path | Permission | Request | Response | Errors and notes |
|---|---|---|---|---|---|
| Ask the knowledge base | `POST /v1/rag/query` | `documents:read`; `chat:use` to generate | `QueryRequest {question (1–2000), limit 1–10 (5), mode: "answer" \| "retrieve", model?: alias}` | 200 `QueryResponse {request_id, answer{status, text?, reason?, generation?, unsupported_sentences[]}, citations[], retrieval{embedding_model, limit, candidates, used}}` | See the status and reason table below. 403 `quality_models_not_enabled`; 429 `quality_concurrency_limited` / `quality_quota_exceeded` (with `Retry-After`); 503 `gateway_saturated`, `retrieval_not_configured`, `embedding_model_unavailable`, `vector_store_unavailable`, `quality_limiter_unavailable`; 502 `provider_error`, `provider_unreachable`, `retrieval_failed`; 504 `provider_timeout`; 404 `model_not_found`. **Single-turn, stateless, non-streaming.** Latency: about 4 s with the default model, 13–25 s with the quality model (CPU). |
| Models | `GET /v1/llm/models` | `gateway:use` | – | `ModelList {items: ModelOut {model (alias), provider, provider_model, external, max_output_tokens, temperature, tier: "standard" \| "quality", available}}` | Model picker. `available` already reflects the workspace opt-ins. Viewers and approvers lack `gateway:use`: hide the picker and use the default. |
| Raw chat | `POST /v1/llm/chat` | `gateway:use` | `ChatRequest {model, messages[{role: system\|user\|assistant, content ≤100k}] (1–100, last = user), max_output_tokens?, temperature?}` | `ChatResponse {id, request_id, model, provider, provider_model, output{role, content}, finish_reason, usage{input_tokens, output_tokens, total_tokens, source}, latency_ms}` | Not grounded in documents. Not used by the MVP UI (Nexus is evidence-first); reserved for assistants (BD-4). |

**`CitationOut`:**
- `label` (`S1`…), `document_id`, `filename`, `document_url` (`/v1/documents/{id}`), `chunk_id`,
  `chunk_index`;
- `char_start` and `char_end`: offsets into the document's normalized text;
- `excerpt`: the first 300 characters of the chunk;
- `score`; `cited` (whether the answer references the label);
- `flags`: `instructions_withheld` and/or `superseded`;
- `document_trust`: `clean`, `flagged`, `approved` or `unscreened`. Quarantined documents never
  appear.

**Answer states the UI must render:**

| `answer.status` | `reason` | UI |
|---|---|---|
| `answered` | – | Answer text with inline `[S1]` chips, citations panel, and an `unsupported_sentences` warning if any |
| `insufficient_evidence` | – | "The documents don't contain enough to answer this", with the retrieved sources shown |
| `no_evidence` | `no_relevant_documents` | "No relevant documents found", suggesting an upload or a rephrase |
| `not_generated` | `retrieval_only` | Sources only (the user chose "Sources only") |
| `not_generated` | `no_model_configured` | Sources only, with an admin hint that no answer model is configured |
| `not_generated` | `external_inference_disabled` | Sources only, explaining the workspace is local-only |

### Agents (Phase 5, ADR-0044)

User sessions only (API keys get 403). No UI yet; documented for the API and later screens.

| Feature | Method and path | Permission | Request | Response | Errors and notes |
|---|---|---|---|---|---|
| List agents | `GET /v1/agents` | `agents:read` | – | `AgentListOut {items: AgentOut[], templates: ["rag_qa", "tool_loop"]}` | At most 200, by name. |
| Create agent | `POST /v1/agents` | `agents:manage` | `AgentIn {name (1–100, one line), description? (≤1000), template, config?}` | 201 `AgentOut {id, name, description, template, config, enabled, version, created_by, created_at, updated_at}` | 422 `invalid_agent_config` (unknown key, out-of-range limit, unknown tool, tools on `rag_qa`, no tool on `tool_loop`); 409 `agent_model_unavailable` (the model must be a configured local, standard-tier alias), `agent_name_taken`. |
| Read / change agent | `GET` / `PATCH /v1/agents/{id}` | `agents:read` / `agents:manage` | `AgentPatch {name?, description?, config?, enabled?}` | `AgentOut` | Every change increases `version`. The template cannot change. No deletion: disable. |
| Start a run | `POST /v1/agents/{id}/runs` | `agents:run` + `documents:read` + `chat:use` | `RunIn {input (1–2000)}`; optional `Idempotency-Key` header | 202 `RunOut` (queued), `Location: /v1/agent-runs/{id}`; 200 with the earlier run when the key repeats | 409 `agent_disabled`, `idempotency_key_reused` (same key, other input), `agent_model_unavailable`; 429 `agent_run_limit` (`Retry-After: 30`); 503 `agents_unavailable` (no document search), `agent_run_enqueue_failed` (retry with the same key). |
| List / read runs | `GET /v1/agent-runs?agent_id&limit&cursor`, `GET /v1/agent-runs/{id}` | `agents:read` | – | `RunPageOut {items, next_cursor}` / `RunOut {id, agent_id, agent_version, status, input, output, error_code, step_count, tool_calls, cancel_requested, created_by, created_at, started_at, finished_at, deadline_at}` | A member sees their own runs, managers all. Someone else's run: 404. `output` on success: `{status, answer, unsupported_sentences, citations[] (metadata + document_url, no text), tool_calls}`. |
| Cancel | `POST /v1/agent-runs/{id}/cancel` | `agents:read` (own run, or manager) | – | `RunOut` | Queued: cancelled at once. Running: stops before its next step. Finished: unchanged. |
| Events | `GET /v1/agent-runs/{id}/events?after&limit` | `agents:read` | – | `EventsOut {run, events[{seq, type, payload, created_at}]}`; with `Accept: text/event-stream`, one SSE event per row (`id: seq`) then `event: end` with the final run | Types: `started`, `retrieved`, `tool_result`, `tool_refused`, `tool_outcome_unknown` (Milestone 2.2: the call was sent, its outcome is unconfirmed; `{tool, reason}`), `model_reply_rejected`, `step`, `answered`, `finished`. Payloads are names and counts, never text. A `tool_result` of a reconciled idempotent call has `reconciled: true`. |

### Tools (Phase 6, ADR-0045)

User sessions only. Guide: `docs/tools.md`.

| Feature | Method and path | Permission | Response | Errors and notes |
|---|---|---|---|---|
| Declared servers | `GET /v1/tools/servers` | `tools:manage` | `{items: [{alias, host, external, available}]}` | Host only; never the URL path, credentials or token. |
| A server's tools | `GET /v1/tools/servers/{alias}/tools` | `tools:manage` | `{items: [{name, title, description, read_only_hint, read_only, allowed, schema_supported, registered, registrable}]}` | Live call to the server. 404 `tool_server_not_found`; 403 `external_tools_not_enabled`; 502 `tool_server_error` (or a more specific `tool_server_*` code). |
| Register | `POST /v1/tools {server, tool}` | `tools:manage` | 201 `ToolOut {id, ref: "tool:<id>", server, tool, description, input_schema, read_only, requires_approval, enabled, usable, unusable_reason, version, created_by, created_at, updated_at}` | 409 `tool_needs_approval` (not vouched read-only), `tool_already_registered`; 422 `unsupported_tool_schema`; 404 `tool_not_found`. |
| List | `GET /v1/tools` | `agents:read` | `{items: ToolOut[]}` | `unusable_reason`: `tool_disabled`, `tool_server_not_configured`, `tool_needs_approval`, `external_tools_not_enabled`. |
| Enable / disable | `PATCH /v1/tools/{id} {enabled}` | `tools:manage` | `ToolOut` | |

### Admin (Phase 9, ADR-0048)

`GET /v1/admin/overview` (`tenant:update`, user sessions only): `{members{total, by_role}, documents{by_status, by_trust}, agents{total, enabled, runs_last_30_days, pending_approvals}, tools{total, enabled, requires_approval}, evaluations{datasets, last_pass_rate}, usage_last_30_days[...], policies{external_inference_enabled, quality_models_enabled, agents_enabled, tools_enabled}}`. Counts only.

Policy switches are workspace settings (`PATCH /v1/tenant {settings}`): `agents_enabled`, `tools_enabled` are on unless exactly `false`; errors `agents_disabled_by_policy` (403), `tools_disabled_by_policy` (403).

### Evaluations (Phase 8, ADR-0047)

User sessions only. `evals:write`: owners, admins, developers; `evals:read`: the same plus members.

| Feature | Method and path | Permission | Notes |
|---|---|---|---|
| Create dataset | `POST /v1/evals/datasets {name, description?, cases: [{question, expected_documents?, must_include?, must_not_include?, expect_decline?}] (1-500)}` | `evals:write` | 201; 409 `eval_dataset_name_taken`. Immutable. |
| List / read datasets | `GET /v1/evals/datasets`, `GET /v1/evals/datasets/{id}` | `evals:read` | The detail includes the cases. |
| Start a run | `POST /v1/evals/datasets/{id}/runs {model?}` | `evals:write` | 202; 409 `eval_model_unavailable` (local standard-tier only), `eval_run_active` (one per workspace); 503 `evaluations_unavailable`, `eval_run_enqueue_failed`. |
| List / read runs | `GET /v1/evals/runs?dataset_id`, `GET /v1/evals/runs/{id}` | `evals:read` | The detail has `summary {cases, passed, pass_rate, retrieval_hit_rate, declines, failures, latency_ms{mean,p95}}` and `results[{case_id, position, question, answer_status, answer, retrieved_documents, retrieval_hit, passed, failures, latency_ms}]`. |
| Cancel | `POST /v1/evals/runs/{id}/cancel` | `evals:write` | Stops between cases. |

### Approvals (Phase 7, ADR-0046)

User sessions with `approvals:decide` (owners, admins, approvers).

| Feature | Method and path | Response | Errors and notes |
|---|---|---|---|
| List | `GET /v1/approvals?status=pending\|approved\|rejected\|expired\|cancelled` | `{items: ApprovalOut[]}` newest first | Overdue requests are expired first. |
| Read | `GET /v1/approvals/{id}` | `ApprovalOut {id, status, run_id, run_url, agent_id, agent_name, run_input, tool, server, server_tool, tool_id, arguments, arguments_sha256, requested_by, requested_at, expires_at, decided_by, decided_at, note, executed, outcome}` | `arguments` is null once executed, rejected, expired or cancelled. `outcome` (Milestone 2.2, additive): null until known, then `succeeded`, `failed`, `refused` (not executed) or `unknown` (it may have run: check the target system). |
| Approve / reject | `POST /v1/approvals/{id}/approve` or `/reject` `{note? (≤1000)}` | `ApprovalOut` | 403 `approval_self_decision` (the run's requester); 409 `approval_already_decided`, `approval_expired`; 503 `approval_resume_failed`. |

A run waiting for a decision has status `awaiting_approval` (event `approval_requested`); a tool
registered without the operator's read-only vouching has `requires_approval: true`. Run events
add `approval_decided` and the `tool_refused` reasons `sensitive_data`, `approval_rejected`
(`already_executed` is no longer emitted since Milestone 2.2: a claimed call whose outcome was
not recorded gives `tool_outcome_unknown` with reason `outcome_not_recorded`). A run's `output.redacted` lists what the guardrails removed from the answer.

Agents: `config.tools` accepts `search_documents` and `tool:<id>`; a tool that cannot be used gives
409 `agent_tool_unavailable` on create, update and start, and fails a queued run with its reason.

`status`: `queued`, `running`, `succeeded`, `failed`, `timed_out`, `cancelled` (`awaiting_approval`
is reserved for Phase 7). `error_code` for `failed`/`timed_out`, for example `step_limit`,
`deadline`, `model_protocol_error`, `agent_changed`, `agent_model_unavailable`,
`retrieval_failed`, or a gateway code (`provider_timeout`, `workspace_quota_exceeded`, ...).

### Health

`GET /healthz` (liveness), `GET /readyz` (`{status, checks}`, 200 or 503) and `GET /.well-known/jwks.json` are public. The frontend uses `/readyz` only for a "service degraded" banner, at most once per 60 s.

## Backend gaps (dependencies for future milestones)

| ID | Gap | Needed for | MVP workaround |
|---|---|---|---|
| **BD-1** | **Resolved in Phase 3 (ADR-0042):** conversations and messages are stored per user (`/v1/conversations`). Original gap: no conversation or message storage or API | Chat history, resuming conversations | MVP keeps the current session's Q&A in memory only (lost on reload; never written to `localStorage`, since answers quote internal documents). Label it "This session". |
| **BD-2** | **Resolved in Phase 3 (ADR-0042):** answers stream as Server-Sent Events and a disconnect cancels the model call. Original gap: no SSE or chunked responses, and no server-side cancel of an in-flight model call on client disconnect | Token streaming, a true "Stop" | Show a progress state with elapsed time. "Stop" aborts the client request only; the server finishes or times out (per-route deadline, G2.13). |
| **BD-3** | **Document content and chunk text:** no endpoint returns document text or a chunk's full text | Document preview, full citation context | Show metadata plus the 300-character excerpt from citations. |
| **BD-4** | **Assistants:** no storage or API (seeded `agents:*` permissions are unused) | AI Assistants screen | The screen is specified but not built; the navigation item is hidden until the API exists. |
| **BD-5** | **Self-service password reset:** CLI only | Forgot password | The screen explains that an administrator can reset it. |
| **BD-6** | **Public client configuration:** signup enabled? version? | Show or hide Register | Try signup and treat 404 as "registration is closed". |
| **BD-7** | **Invitation email delivery** | Invite flow | Show the accept link once, to copy and share manually. |
| **BD-8** | **Partial or conditional settings update:** `PATCH /v1/tenant` replaces all settings, without ETag | Safe toggles (quality opt-in) | GET, merge, PATCH immediately, then refetch. Low concurrency in practice. |
| **BD-9** | **Document search, sort and status filters, and workspace stats** (counts by status and trust) | Knowledge Base search, Overview tiles | Filter the loaded pages client-side; counts are over loaded pages only ("at least N"). Trust filter is server-side. |
| **BD-10** | **Partly resolved in Phase 2 (ADR-0041):** `GET /v1/llm/usage` aggregates the workspace's usage; the Activity screen does not show it yet. Original gap: usage and request history API (`llm_usage_events` exists, nothing lists it) | Activity: model usage, latency, errors | The Activity screen shows the audit log only. |
| **BD-11** | **Evaluation results API** (evaluations are offline, files in `evals/results`) | Evaluations view | Out of MVP. |
| **BD-12** | **Session management:** list or revoke one's own sessions | Security settings | Change password (revokes other sessions) and log out. |
| **BD-13** | **A short grace period for the previous refresh token** (found in G2.19): today a renewal that overlaps another, or whose response is lost, revokes the session | Reliable sessions across reloads on slow connections | The client sends renewals with `keepalive` and waits up to 2 s for one left behind by a closed page (docs/frontend.md). A renewal slower than that can still cost the session. A security decision for the backend owner, not made here. |
