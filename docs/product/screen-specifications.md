# Screen specifications (G2.14)

**How to read this document:**
- Layouts are drawn in [wireframes.md](wireframes.md).
- Endpoints and error codes are in [api-contract.md](api-contract.md).
- Permissions refer to the `permissions[]` list from `GET /v1/me`.
- Copy in quotes is the actual UI text, sentence case.

**States every data view implements:**
- **Loading:** a skeleton with the final layout shape. Never a page-wide spinner.
- **Empty:** one sentence and at most one primary and one secondary action.
- **Error:** what failed, "Try again", and the request id (`X-Request-ID`) under "Details".
- **Permission:** "You don't have access to this" plus the role that would.
- **Success:** a toast only for actions the user started.

## A. Authentication

### A1. Login (`/login`)
- **Fields:**
  - Email (type email, autocomplete `username`).
  - Password (autocomplete `current-password`, show/hide toggle).
  - "Workspace" (optional, collapsed under "Signing in to a specific workspace?"): sent as
    `tenant_slug`.
- **Submit:** `POST /v1/auth/login`. While pending, the button shows a spinner and is disabled.
- **Success:**
  - Keep `access_token` and `csrf_token` in memory.
  - Fetch `GET /v1/me`.
  - Go to `?next=` (only if it is a same-origin `/w/…` path), otherwise to `/w/<tenant.slug>`.
- **Errors:**
  - 401: "Email or password is incorrect." Generic, as the backend requires.
  - 429: "Too many attempts. Try again in N seconds", counting down from `Retry-After`, with the
    button disabled.
  - 503: "Sign-in is temporarily unavailable."
  - Network failure: "Can't reach Nexus. Check your connection."
- **Links:** "Forgot password?" goes to A3. "Create an account" goes to A2 (it is always shown; A2
  handles a closed registration).
- **Empty state:** none.

### A2. Register (`/signup`)
- **Fields:**
  - Full name (≤200).
  - Work email.
  - Password, with the backend's policy shown as hints.
  - Organization name (1–200).
  - Workspace URL, prefilled from the name as `nexus/…/<slug>`, validated against
    `^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$`.
- **Submit:** `POST /v1/auth/signup`. Success (201) behaves like login.
- **Errors:**
  - 404: the page switches to "Registration is closed. Ask an administrator for an invitation."
    (BD-6: there is no way to know beforehand.)
  - 409: "That workspace URL or email is already in use."
  - 422: field errors mapped from `detail`.
  - 429: as in A1.

### A3. Forgot password (`/forgot-password`)
- There is no API (BD-5). The page states: "Password resets are done by your Nexus administrator.
  Contact them to get a temporary password." It links back to sign-in. No form, so nothing appears
  to be sent.

### A4. Accept invitation (`/invite?token=…`)
- **Fields:** full name (optional) and password. The token comes from the URL and is never
  displayed.
- **Submit:** `POST /v1/invitations/accept`; on success, go to the workspace.
- **400:** "This invitation is invalid or has expired. Ask for a new one."
- **Clean-up:** the token is removed from the address bar and history (`history.replaceState`) as
  soon as the page opens, and kept in memory only. **G2.15:** this is stricter than the original
  "after success"; a reload then needs the link again.

### A5. Session expiry and authorization states
- **Access token expiry:** silent refresh about 60 s before `expires_in`, single-flight across
  tabs (see [frontend-architecture.md](frontend-architecture.md#authentication-and-session)).
- **Refresh 401 (session revoked or expired):**
  - Clear memory and caches, then go to `/session-expired`: "Your session ended. Sign in again to
    continue." Keep `next`.
  - Unsent input (the question draft) is held in memory for the current page only, not in storage.
- **403 on a call:** an inline permission state in the affected region, not a full-page redirect.
- **`/403`:** for whole pages the role can't use: "You don't have access to this page. Your role:
  <role>."
- **`/404`:** "Not found." Also used for other workspaces' resources, because the backend makes
  them indistinguishable.

## B. Overview (`/w/:slug`)

**Purpose:** the workspace at a glance, and the start of the first-run path.

- **Header:** "Overview". Primary action: "Ask a question", or "Upload documents" if the workspace
  is empty.
- **Knowledge Base health tiles.** Neutral cards, a number and a label:
  - "Ready", "Processing", "Failed": from loaded document pages, up to 5 pages of 100. Shown as
    "≥ N" if more pages exist (BD-9 for exact counts).
  - "Needs review": flagged count from `GET /v1/documents?trust=flagged&limit=100`. Shown with the
    "Review" link when `tenant:update`.
- **Recent documents:** the 5 newest (from the same list) with filename, status dot, trust badge
  and relative time. "View all" goes to Knowledge Base.
- **Recent questions (this session):** the in-memory Ask history (BD-1); hidden when empty.
- **Recent activity:** the last 5 audit entries (`GET /v1/audit-log?limit=5`), only with
  `audit:read`. Shown as "<actor> <action> <resource>" with time.
- **Quick actions:** Upload documents (`documents:write`), Ask a question, Invite people
  (`members:manage`).
- **Empty workspace** (zero documents), as a three-step checklist:
  1. "Upload your first document". Primary; disabled with "Ask a member to upload" for viewers.
  2. "Wait for processing".
  3. "Ask a question about it".

  Steps tick automatically as state changes.
- **Loading:** tile skeletons and three list-row skeletons.
- **As built (G2.16):**
  - "Recent questions" waits for the Ask page (G2.17), and "Invite people" for the members
    screens (G2.18); neither is shown yet.
  - Activity lines read "You / A member / An API key <action>", because the audit API returns
    actor ids, not names.
  - The checklist stays until a document is Ready; tiles appear as soon as there is a document.
- **Error:** per region. Regions fail independently.

## C. Ask (`/w/:slug/ask`), the "AI Chat" of the MVP

**Purpose:** ask the workspace's documents and inspect the evidence.

- **Layout:** the conversation column (max 760 px) and the **Sources panel** on the right (400 px,
  collapsible). Below 1024 px the panel becomes a sheet.

**As built (G2.17), where it differs from the text below:**
- **Model choice is kept in memory only,** not in `localStorage`.
- **"Default" is the first choice** and sends no `model`. The API doesn't expose which route is
  the default, so the page doesn't guess.
- **One honest pending line** ("Searching your documents and writing an answer… N s") replaces the
  two simulated phases.
- **No history rail.** The page shows the session's questions as a thread, and the Overview lists
  recent ones.
- **`?about=` carries the document id.** The banner states that retrieval can't be limited to one
  document.
- **Clicking a citation chip selects its source card;** the card's filename opens the document
  detail panel.

### Question composer (bottom of the column)
- A multiline textarea (1–2000 characters, with a counter after 1,800).
- Enter sends; Shift+Enter adds a new line; `/` anywhere focuses it.
- **Model tier picker** (only with `gateway:use`; data from `GET /v1/llm/models`):
  - Shows `tier: standard` routes as "Fast": the configured default is the first standard
    available route. Quality routes are shown as "Quality · slower".
  - Unavailable quality routes appear disabled: "Not enabled for this workspace" (for admins, with
    a link to Settings → Workspace).
  - External routes are labelled "External provider"; a local-only workspace shows them disabled.
  - The choice is sent as `model` (the alias). No choice sends no `model`, so the server default
    applies.
  - The choice is remembered per browser (`localStorage`: the alias only, never content).
- **"Sources only" toggle:** sends `mode: "retrieve"`. It is the admin retrieval test and the
  fastest way to find documents.
- **Advanced** (a popover): "Sources to use", `limit` 1–10 (default 5).

### Turn rendering (each question is one turn)
- **The user's question,** shown as plain text.
- **While pending:** an "Searching documents…" skeleton, then "Writing answer…".
  - The two phases are simulated: the API is a single request. After 1.5 s the label changes, and
    elapsed seconds are shown.
  - With a quality model: "Quality model · usually 10–30 s".
  - **"Stop"** aborts the fetch (AbortController) and marks the turn "Stopped". The server-side
    call is not cancelled (BD-2); the copy doesn't claim it is.
- **Answer by `answer.status`:**
  - **`answered`:** the text, with `[S1]` labels rendered as citation chips (focusable). Hovering
    or focusing a chip shows the excerpt and filename, and clicking selects it in the Sources
    panel.
    - Footer: model label (`generation.model`, plus the Quality badge), `latency_ms` as "4.1 s",
      copy answer, and "Ask again with Quality" (when a quality route is available and Quality
      wasn't used).
  - **`unsupported_sentences`** (non-empty): an amber note, "Some sentences aren't clearly
    supported by the cited sources," which expands to the list. The sentences are also underlined
    with a dotted line in the text.
  - **`insufficient_evidence`:** a neutral note, "The documents don't contain enough to answer
    this." Sources are still shown, with the action "Rephrase".
  - **`no_evidence`:** "No relevant documents found." Actions: "Upload documents"
    (`documents:write`) and "Rephrase".
  - **`not_generated`:**
    - `retrieval_only`: sources only, labelled "Sources only".
    - `no_model_configured`: "No answer model is configured. Showing sources." For admins, plus
      "Ask your operator to configure a model route."
    - `external_inference_disabled`: "This workspace only uses local models. Showing sources."
- **Errors** (per turn, with "Try again" re-sending the same question and options):
  - 429 `quality_concurrency_limited`: "A quality answer is already running in this workspace.
    Try again in a moment." Auto-retry is offered once after `Retry-After`.
  - 429 `quality_quota_exceeded`: "Today's quality-model limit for this workspace is used up.
    Resets in <h> h." Offers "Ask with Fast".
  - 403 `quality_models_not_enabled`: "Quality isn't enabled for this workspace." Falls back to
    offering "Ask with Fast". **There is no automatic fallback.**
  - 504 `provider_timeout`: "The model took too long to answer." Offers "Try again" and "Ask with
    Fast".
  - 503 (`gateway_saturated`, `vector_store_unavailable`, `embedding_model_unavailable`,
    `quality_limiter_unavailable`, `retrieval_not_configured`): "Nexus is busy or partly
    unavailable. Try again shortly." The code goes in Details.
  - 502 (`provider_error`, `provider_unreachable`, `retrieval_failed`): "Something went wrong
    getting an answer."
  - 404 `model_not_found`: refetch models and reset the picker.

### Sources panel
- **Groups:**
  - **"Cited in answer"** (`cited: true`), in label order.
  - **"Also retrieved"** (`cited: false`), collapsed by default.
- **Citation card:**
  - Label chip and filename (link to the document detail).
  - Chunk number, and score as a thin bar with the number on hover.
  - The excerpt (300 characters; "…" if truncated).
  - **Trust badge** (`document_trust`): Clean, Flagged, Approved or Unscreened.
  - Flags as small notes: "Instructions withheld" (`instructions_withheld`) and "Marked
    superseded" (`superseded`).
- **Opening a citation:** the document detail (D3) with `char_start` and `char_end` noted.
  Highlighting the span in context needs BD-3. Until then the panel shows "Characters
  1,240–1,598 of the document" and the excerpt.
- **Retrieval footer:** "Used 4 of 7 candidates · bge-small" (from `retrieval`).

### Session history (left rail, collapsible)
- "This session": the list of questions, in memory only (BD-1). It is lost on reload, and the
  rail says so in its empty state.
- "New question" clears the composer and scrolls to a blank turn.

### Permissions
- Ask needs `documents:read`, which every role has. Answers need `chat:use`, which every role has.
- The model picker needs `gateway:use`; without it the default model is used and the picker is
  hidden.

## D. Knowledge Base (`/w/:slug/knowledge`)

### D1. Document list
- **Header:** "Knowledge Base". Tabs: "Documents", and "Review" with a count (`tenant:update`).
  Primary: "Upload documents" (`documents:write`).
- **Toolbar:**
  - Filename filter: client-side over the loaded pages, labelled "Filter loaded documents".
  - Trust filter: All, Clean, Flagged, Approved, Quarantined, Unscreened (server-side `trust=`).
  - Status filter: Queued, Processing, Ready, Failed, Cancelled (client-side; the backend's five
    states, G2.16).
- **Table columns:**
  - Name: icon by type, filename, and size underneath.
  - Status: a status dot with "Queued", "Processing", "Ready", "Failed" or "Cancelled". "Failed"
    carries a tooltip with the `error_code` in human words (table below).
  - Trust: a badge (Clean, Flagged, Approved, Quarantined, or "—" while unscreened or processing).
  - Chunks.
  - Uploaded: relative time, with the absolute time in a tooltip.
  - Actions: a row menu (`⋯`).
- **Row menu, gated per row:**
  - "View details";
  - "Retry processing" (failed or stale processing; `documents:write`);
  - "Re-index" (ready; `documents:write`);
  - "Approve" / "Quarantine" (`tenant:update`, by transition rules);
  - "Copy document ID";
  - "Delete…" (`documents:write`), shown in danger red.
- **Pagination:** "Load more" (cursor) at the bottom; 50 per page.
- **Polling:** while any visible row is Queued or Processing (see the API contract).
- **Empty:** "No documents yet. Upload text or Markdown files to start asking questions." Primary:
  "Upload documents".
- **Empty with a filter:** "No documents match these filters." Action: "Clear filters".

**Error codes in human words:**

| `error_code` | Text |
|---|---|
| `object_missing`, `content_mismatch` | "The stored file is missing or changed. Upload it again." |
| `invalid_content`, `no_content` | "The file has no readable text." |
| `too_many_chunks` | "The document is too large to index." |
| `embedding_model_unavailable`, `embedding_failed`, `vector_store_unavailable`, `storage_unavailable` | "A processing service was unavailable. Retry processing." |
| any other | "Processing failed (<code>). Retry, or contact an administrator." |

### D2. Upload (dialog and drag and drop)
- **Entry points:** the "Upload documents" button, or dragging files onto the Knowledge Base page.
  A full-page drop overlay appears: "Drop .txt or .md files to upload."
- **Client checks** before sending, mirroring the backend:
  - extension `.txt`, `.md` or `.markdown`;
  - size between 1 byte and 10 MiB;
  - name: no `/ \ < > : " | ? *`, no control characters, no leading dot, at most 255 characters.
  - Rejected files are listed with the reason and never sent.
- **Sending:**
  - One request per file, at most 2 in parallel, via XHR for progress.
  - `POST /v1/documents?filename=<encoded>` with `Content-Type: text/markdown` or `text/plain`.
- **Queue list:** one row per file with filename and a progress bar, then a state:
  - "Uploaded · Queued for processing" (201);
  - "Too large" (413), "Unsupported type" (415), "Not readable text" (422 `invalid_content`),
    "Empty file" (422 `empty_document`), "Invalid file name" (422 `invalid_filename`);
  - "Storage unavailable — retry" (503).
- **Closing the dialog doesn't cancel** uploads already sent. Rows then appear in the table and are
  polled.
- **Never** read file contents into logs, analytics or `localStorage`.

### D3. Document detail (side panel or page: `/w/:slug/knowledge/:documentId`)
- **Sections:**
  - **Summary:** filename, type, size, SHA-256 (truncated, copyable), uploaded by (user or API
    key), uploaded at.
  - **Processing:** status, attempts, chunks, last update, error. "Retry processing" when allowed.
  - **Index:** from `GET …/index-status`, on demand ("Check index"). Shows state (Complete,
    Partial, Missing, Excess, Not indexed, Unavailable), chunks against indexed points, and the
    embedding model. "Re-index" when Ready.
  - **Trust:**
    - level badge;
    - "Screened at <time> by ingestion | re-index";
    - instruction-like sentences found (N);
    - flagged chunks (N);
    - "Marked superseded" when applicable;
    - reviewed at;
    - review actions (`tenant:update`).
  - **Preview:** "Previewing document text isn't available yet" (BD-3), with "Ask about this
    document", which pre-fills Ask with the filename in the question.
- **Danger zone:** "Delete document…" opens a confirm dialog: "It will be removed from answers
  immediately. This can't be undone from the app."

### D4. Review queue (`/w/:slug/knowledge/review`, `tenant:update`)
- **List:** `GET /v1/documents?trust=flagged`.
- **Row:** filename, findings ("2 instruction-like sentences in 1 chunk"), uploaded by, time.
- **Row actions:**
  - **"Approve":** a confirm dialog, "Approved documents are used in answers. Instruction-like
    text is still withheld from the model at answer time."
  - **"Quarantine":** a confirm dialog, "Quarantined documents are excluded from all answers
    immediately. You can approve them later."
- **Secondary tab "Quarantined"** (`trust=quarantined`), with "Approve".
- **Keyboard:** J and K move between rows; A approves; Q quarantines (each opens its confirm
  dialog).
- **Errors:**
  - 409 `trust_transition_not_allowed`: "This document's status changed. Refreshing…", then
    refetch.
  - 409 `document_not_screened`: "Not screened yet. Re-index it to screen it."
- **Empty:** "Nothing to review. New uploads that contain instruction-like text appear here."
- **Workspace re-index** (an admin tool, in a Review tab menu: "Re-index workspace…"):
  - The dialog explains the choice "Only incomplete documents (recommended)" versus "All
    documents".
  - It loops `POST /v1/documents/reindex` over `next_after` and shows a running summary (queued,
    already complete, unknown, failed).

## E. AI Assistants (future, BD-4)

**Not built in the MVP; the navigation item is hidden.** Specified so the backend milestone can
size it:

- **List:** name, description, model tier, knowledge scope, last edited, owner.
- **Create/edit:**
  - name and description;
  - instructions (a system prompt, max ~4,000 characters, shown with a warning that instructions
    can't override trust screening);
  - knowledge scope: all documents, or selected documents (needs BD-4 scope storage and retrieval
    filtering);
  - model tier: Fast or Quality, which must respect the workspace opt-in and limits;
  - visibility: workspace or private.
- **Permissions:** the seeded `agents:read`, `agents:run` and `agents:manage` map to view, use and
  create/edit.
- **Explicitly not planned:** visual workflow builders, tools or actions, web access.

## F. Activity (`/w/:slug/activity`, `audit:read`)

- **Audit log table** from `GET /v1/audit-log`. Columns:
  - time;
  - actor (user name resolved from members, "API key <prefix>", or "System");
  - action (human label, plus the raw `action` in a tooltip);
  - resource;
  - outcome (Success or Denied dot);
  - IP;
  - request id (copyable).
- **Filters** (query string): action (text), outcome, resource type, actor, and date range
  (`from`, `to`). "Load more" pagination.
- **Row expansion:** `details` as key–value pairs (they already exclude secrets), the user agent,
  and the session id (truncated).
- **Tabs reserved for later:** "Usage" (BD-10) and "Evaluations" (BD-11). They are not shown until
  their APIs exist.
- **Never shown anywhere:** prompts, answers, document text, reasoning, tokens or secrets. The API
  doesn't return them, and the UI must not add them from local state.

## G. Settings (`/w/:slug/settings/*`)

Left sub-navigation. Sections are visible per permission.

| Section | Contents | API and permission |
|---|---|---|
| **Profile** (everyone) | Name and email, read-only (no profile-update API). "Change password": current and new password, with the note "Signs you out on other devices". | `GET /v1/me`, `POST /v1/me/password` |
| **Workspace** | Name (editable with `tenant:update`); URL slug (read-only); plan and status. **"Quality model" toggle:** "Allow members to choose the Quality model (slower, more accurate on hard questions). Limited per workspace." **"External providers"** (read-only status, e.g. "Local only"). Changing it is an operator decision that needs provider keys; shown only if external routes exist. | `GET`/`PATCH /v1/tenant`; the toggle does GET, merge settings, then PATCH (BD-8) |
| **Members** | Members table (name, email, role, status, joined); role change dropdown (ranks ≤ yours, never yourself); remove…; **Invitations** tab: invite (email and role), pending list, revoke. After an invite: a one-time dialog with the accept link (`<origin>/invite?token=…`), "Copy link" and "This link is shown once." | `/v1/members*` (`members:read`, `members:manage`), `/v1/roles`, `/v1/invitations*` |
| **API keys** | Table (name, key prefix, role, created by, last used, expires, status); "Create API key" (name, role ≤ yours, optional expiry), then a **one-time secret dialog** with Copy and "I've stored this key", the only way to close it; revoke… (final). | `/v1/api-keys*` (`apikeys:manage`) |
| **Models** | Read-only list from `/v1/llm/models`: alias, tier (Fast or Quality), provider (Local or External), max output, available (plus the reason when not). Routes are configured by the operator in the models file; the page says so. | `gateway:use` |
| **Security** | MVP: change password (links to Profile), "Sign out" (this device). "Sign out everywhere" and session list are BD-12. | – |

**Errors:**
- 409 or 422 from members: "You can't change your own role", "Only owners can manage owners", and
  "The last owner can't be removed". These are mapped from the status, because identity errors
  carry no `code`. The dialog stays open with the message.
