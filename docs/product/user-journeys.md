# User journeys (G2.14)

**Format.** Each journey is a table: user action, UI response, API interaction, then the states.
Endpoints are exact ([api-contract.md](api-contract.md)). "Permission" lists what the backend
enforces and what the UI gates.

## 1. New user registration and first sign-in

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Opens `/signup` | Form; workspace URL prefilled from the organization name | – |
| 2 | Submits | Button busy; fields locked | `POST /v1/auth/signup` |
| 3 | – | On 201: tokens kept in memory, cookies set by the server; go to `/w/<slug>` | `GET /v1/me` |
| 4 | Lands on Overview | Empty-workspace checklist | `GET /v1/documents?limit=100` (empty) |

- **Loading:** submit spinner, then Overview skeleton.
- **Empty:** the Overview checklist.
- **Success:** the user is the founding **owner**.
- **Failure:**
  - 404: "Registration is closed. Ask an administrator for an invitation."
  - 409: URL or email already in use.
  - 422: field errors.
  - 429: countdown.
- **Permission:** public endpoint; signup is enabled by the operator (`NEXUS_SIGNUP_ENABLED`).
- **Invited users** take journey 10b instead.

## 2. Creating or entering a workspace

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Signs in with several memberships | Lands in the session's workspace; the switcher lists the others with roles | `POST /v1/auth/login`, `GET /v1/me` (`tenants[]`) |
| 2 | Chooses another workspace in the switcher | Confirms the change if a question or upload is in progress, then switches | `POST /v1/auth/switch-tenant {tenant_id}` |
| 3 | – | Clears the cache; goes to `/w/<new-slug>`; other tabs follow over `BroadcastChannel` | `GET /v1/me` |

- **Loading:** a full-content skeleton during the switch.
- **Success:** the header shows the new workspace name.
- **Failure:** 404 (no longer a member): "You're no longer a member of that workspace." The list is
  refetched.
- **Permission:** membership is required; non-members get 404.
- **Creating** an additional workspace while signed in has no API. It is done by signing up again
  (a new account), which is noted as a later need.

## 3. Uploading the first document

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Clicks "Upload documents" or drops files | Dialog (or drop overlay); files validated client-side | – |
| 2 | – | Each valid file uploads with a progress bar, at most 2 in parallel | `POST /v1/documents?filename=…` (raw body, `text/markdown` or `text/plain`) |
| 3 | – | Row: "Uploaded · Queued for processing"; the table gains the row (Queued) | 201 `DocumentOut` |

- **Loading:** per-file progress.
- **Empty:** the dialog's drop zone.
- **Success:** a toast, "2 documents uploaded."
- **Failure:**
  - Client-side rejections (type, size, name) are never sent.
  - Server responses: 413, 415, 422 (`invalid_filename`, `empty_document`, `invalid_content`) and
    503 `storage_unavailable`, each with a per-file message.
- **Permission:** `documents:write`. Viewers and approvers see no upload button; the Overview
  checklist step says "Ask a member to upload".

## 4. Waiting for document processing

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Stays on Knowledge Base or Overview | Status dot "Queued", then "Processing" | Poll `GET /v1/documents` (2 s for 30 s, then 5 s) while any visible row is pending or processing |
| 2 | – | "Ready"; trust badge appears (Clean or Flagged); chunk count | – |
| 3a | Document fails | "Failed" with the reason; "Retry processing" | `POST /v1/documents/{id}/ingestion` |

- **Loading:** animated "Processing" dot.
- **Empty:** n/a.
- **Success:** the Overview checklist ticks step 2 and enables "Ask a question".
- **Failure:**
  - `ingestion.error_code` mapped to human text.
  - 409 `ingestion_not_retryable` on retry: refresh the row.
  - A document processing for more than 15 minutes shows "Taking longer than usual. Retry
    processing", which the backend accepts as stale.
- **Permission:** `documents:read` to watch; `documents:write` to retry.

## 5. Asking a question about uploaded knowledge

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Types a question and presses Enter | The turn appears; "Searching documents…" with elapsed time; [Stop] | `POST /v1/rag/query {question, limit: 5, mode: "answer", model?}` |
| 2 | – | Answer with `[S1]` chips, the model label, latency; the Sources panel fills | 200 `QueryResponse` |
| 2b | Weak evidence | "The documents don't contain enough to answer this" plus sources | `answer.status = insufficient_evidence` |
| 2c | Nothing found | "No relevant documents found" plus [Upload documents] | `no_evidence` |

- **Loading:** a two-phase label (simulated; one request).
- **Empty** (before the first question): "Ask anything about your workspace's documents," with up
  to 3 suggested question starters built from recent filenames. These are generic templates, never
  text from the documents.
- **Success:** the answer is rendered and the history rail gains the entry (memory only).
- **Failure:**
  - 504 `provider_timeout`: offer "Try again" or "Ask with Fast".
  - 503, 502 and 429: per-code text (screen spec C).
  - Network failure: "Couldn't reach Nexus", with "Try again".
- **Stop:** aborts the fetch; the turn shows "Stopped". The server may still finish (BD-2).
- **Permission:** `documents:read` and `chat:use` (all roles). The model picker needs
  `gateway:use`.

## 6. Inspecting citations and source documents

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Hovers or focuses `[S1]` | Tooltip: filename, trust badge, the first 160 characters of the excerpt | none (from `citations[]`) |
| 2 | Clicks `[S1]` | The Sources panel scrolls to and highlights the card | – |
| 3 | Opens "Also retrieved" | Uncited sources, with scores | – |
| 4 | Clicks the filename on a card | Document detail panel: metadata, trust, index; "Characters 1,240–1,598" | `GET /v1/documents/{id}` |

- **Loading:** a detail panel skeleton.
- **Empty:** a card with no excerpt can't occur (excerpts are always present).
- **Success:** the user sees the exact source and its trust status.
- **Failure:**
  - 404 on detail: "This document was deleted after the answer was given."
  - Flags are explained inline: "Instructions withheld: Nexus hid instruction-like text in this
    source from the model." "Marked superseded: this source says it has been replaced."
- **Limitation:** full text with the span highlighted needs BD-3.
- **Permission:** `documents:read`.

## 7. Reviewing a flagged document

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Sees "Needs review (2)" on Overview, or the Knowledge Base badge | Navigates to the Review tab | `GET /v1/documents?trust=flagged` |
| 2 | Opens a row | Detail: findings counts, uploader, screening version | `GET /v1/documents/{id}` |
| 3 | Presses "Quarantine" (or Q) | Confirm dialog with its consequence | – |
| 4 | Confirms | Row leaves the queue; toast "Quarantined. Excluded from answers." | `POST /v1/documents/{id}/trust {decision: "quarantine"}` |
| 4b | Or "Approve" | Toast "Approved. Instruction-like text is still withheld from the model." | `{decision: "approve"}` |

- **Loading:** list skeleton; button busy during the call.
- **Empty:** "Nothing to review…"
- **Success:** the queue count decrements, and the audit log gains `document.trust_changed`.
- **Failure:**
  - 409 `trust_transition_not_allowed`: refetch with "This document's status changed".
  - 409 `document_not_screened`: offer "Re-index".
  - 404: removed from the list.
- **Permission:** `tenant:update` (owners and admins, user session). Everyone else never sees the
  Review tab. Their trust badges are read-only.

## 8. Re-indexing a document

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Detail → "Check index" | State, for example "Missing · 0 of 3 vectors" | `GET /v1/documents/{id}/index-status` |
| 2 | Clicks "Re-index" | Button busy, then "Re-index queued" | `POST /v1/documents/{id}/reindex` |
| 3 | – | Polls index status every 3 s for up to 2 min, until "Complete · 3 of 3" | `GET …/index-status` |
| 3b | Admin, whole workspace | Dialog; a loop over pages with a running summary | `POST /v1/documents/reindex {only_incomplete, after, limit}` |

- **Loading:** the polling indicator "Re-indexing…".
- **Success:** "Index complete."
- **Failure:**
  - 409 `reindex_not_allowed`: "Only documents that finished processing can be re-indexed."
  - `queued: false`: "Couldn't queue the re-index. Try again."
  - Polling time-out: "Still re-indexing. Check again later."
- **Permission:** `documents:write` for one document; `tenant:update` for the workspace.

## 9. Enabling and selecting the quality model

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Admin opens Settings → Workspace | "Quality model" toggle off | `GET /v1/tenant` |
| 2 | Turns it on | Confirm: "Members can choose the slower Quality model. Limited per workspace." | – |
| 3 | Confirms | Toggle on; toast | `GET /v1/tenant`, then `PATCH /v1/tenant {settings: {…current, quality_models_enabled: true}}`, then refetch |
| 4 | Member opens the model picker on Ask | "Quality" is now enabled | `GET /v1/llm/models` (`available: true`) |
| 5 | Selects Quality and asks | Pending note "usually 10–30 s"; answer labelled "Quality" | `POST /v1/rag/query {…, model: "<quality alias>"}` |

- **Loading:** a toggle spinner; a long pending state on Ask.
- **Empty:** no quality route configured. The toggle shows "No quality model is configured by your
  operator" and is disabled.
- **Success:** answers carry the Quality badge.
- **Failure:**
  - 403 `quality_models_not_enabled` (switched off meanwhile): "Quality isn't enabled", with
    [Ask with Fast].
  - 429 `quality_concurrency_limited` (another quality answer is running) and 429
    `quality_quota_exceeded` (resets at UTC midnight).
  - 503 `quality_limiter_unavailable`.
  - 504 after the route's deadline.
- **Permission:** the toggle needs `tenant:update`; choosing the model needs `gateway:use`; the
  backend also enforces the workspace opt-in.

## 10. Inviting and managing members

**10a. Invite (admin)**

| Step | User action | UI response | API |
|---|---|---|---|
| 1 | Settings → Members → "Invite member" | Dialog: email and role (roles at or below your rank) | `GET /v1/roles` |
| 2 | Submits | One-time dialog with the accept link and copy | `POST /v1/invitations {email, role}` returns `{invitation, token}` |
| 3 | Copies and shares it out of band | The Invitations tab lists it as pending | `GET /v1/invitations?status=pending` |
| 4 | Optionally revokes | Row removed | `DELETE /v1/invitations/{id}` |

**10b. Accept (invitee)**

- Opens the link (`/invite?token=…`), sets a name and password, then lands in the workspace.
  Endpoints: `POST /v1/invitations/accept`, then `GET /v1/me`.
- **Failure:** 400 "This invitation is invalid or has expired."

**10c. Manage**

- Change role: a dropdown, with confirmation for demotions (`PATCH /v1/members/{id} {role}`).
- Remove: confirm, then `DELETE /v1/members/{id}`.
- **Failure:** 403 or 409. "You can't change your own role", "You can only manage roles at or
  below your own", and "The last owner can't be removed or demoted". The UI also prevents these
  where it can know.

**For all of journey 10:**
- **Loading:** table skeleton.
- **Empty:** "No pending invitations."
- **Permission:** `members:read` to view; `members:manage` (owners and admins, user session) to
  invite, change or remove. There is no email delivery (BD-7).
