# Information architecture (G2.14)

## Final navigation

The proposed starting point was Overview, AI Chat, Knowledge Base, AI Assistants, Activity &
Evaluations and Settings. Decisions:

| Item | Decision | Why |
|---|---|---|
| Overview | **Keep** | Landing page, workspace health, and the first-run path |
| AI Chat | **Rename to "Ask"** | The backend offers single-turn, evidence-grounded questions (`/v1/rag/query`), not persisted multi-turn chat (BD-1). "Ask" is honest and avoids the generic-chat framing. It becomes "Chat" when conversations land. |
| Knowledge Base | **Keep**, with a "Review" tab for admins | Documents, upload and trust triage in one place |
| AI Assistants | **Hidden until BD-4** | No backend; an empty navigation item misleads. Specified for later in [screen-specifications.md](screen-specifications.md#e-ai-assistants-future-bd-4). |
| Activity & Evaluations | **"Activity", owners and admins only** | Only the audit log has an API. Evaluations (BD-11) and usage (BD-10) come later as tabs. |
| Settings | **Keep** | Profile for everyone; workspace sections gated by permission |

### Sidebar

```text
[N] Nexus                         (logo, links to Overview)
┌ Workspace switcher ───────────┐
│ ● Acme Ops        acme-ops  ▾ │  current workspace name and slug
└───────────────────────────────┘
  Overview                 g o
  Ask                      g a   (also "/" from anywhere: focus the question)
  Knowledge Base           g k   badge: number of flagged documents (admins)
  Activity                 g y   (audit:read only)
─────────────────────────────────
  Settings                 g s
─────────────────────────────────
  ● Local inference              (shown when every available model is local)
  [avatar] Priya S. ▾            profile menu
```

- **Order and shortcuts.** Items follow frequency of use. Two-key "g" shortcuts are shown in
  tooltips and in the shortcuts panel (`?`).
- **Hiding versus disabling.** Items the user can never use are **hidden** (Activity without
  `audit:read`). Actions inside pages are hidden when the role can never perform them, and
  **disabled with a reason** only when a state blocks them (for example "Re-index is available when
  processing is complete").

### Workspace switcher

- **Source:** `GET /v1/me` returns `tenants[]` (id, slug, name, role); the current one is
  `tenant`.
- **Contents:** each workspace with its name, slug and the user's role, then
  "Join with an invitation link…", which opens the accept page.
  - There is no "create workspace" while signed in: the API creates workspaces only through signup
    (a new account). Noted as a later need.
- **Switching** calls `POST /v1/auth/switch-tenant`.
  - The backend revokes the old session and issues a new one, so the client clears the whole query
    cache and navigates to `/w/<new-slug>`.
  - Other open tabs are told over a `BroadcastChannel("nexus-session")` and follow; their old
    session is no longer valid.
  - **One browser profile has one active workspace at a time.** The refresh cookie is shared, so
    two tabs can't hold different workspaces.

### User menu (avatar)

- Name and email (from `/v1/me`) and the role in this workspace.
- Profile & password: Settings → Profile.
- Keyboard shortcuts (`?`).
- Theme: Dark (default), Light or System.
- Log out (`POST /v1/auth/logout`).

### Global search and command menu

- **Cmd/Ctrl+K opens the command menu.** No new APIs are needed. It offers:
  - navigation: every visible page and settings section;
  - actions: "Upload documents", "Ask a question", "Switch workspace…" and "Review flagged
    documents" (admins);
  - documents: filename matches against the **already loaded** document pages.
- **Why not a global document search.** There is no server-side document search (BD-9). The
  command menu is honest about this: "Searching loaded documents (N). Open Knowledge Base for all."
- **The question box is not global search.** Asking the knowledge base is the Ask page; `/`
  focuses it.

### Primary action per page

| Page | Primary (orange) | Secondary |
|---|---|---|
| Overview (empty) | Upload documents | Invite people (`members:manage`) |
| Overview (has documents) | Ask a question | Upload documents |
| Ask | Ask (submit) | Sources only (toggle), model tier |
| Knowledge Base | Upload documents (`documents:write`) | Filter by trust |
| Knowledge Base, Review tab | – (row actions Approve / Quarantine) | – |
| Settings, Members | Invite member | – |
| Settings, API keys | Create API key | – |

### Breadcrumbs and page header

- **Header** (56 px): breadcrumb on the left, page actions on the right. The workspace is not
  repeated; it lives in the switcher.
- **Breadcrumb pattern:** `Knowledge Base / policy-2026.md`, `Settings / Members`. The last
  segment is the page title (h1), and earlier segments are links.
- **Detail views** (document detail) open as a **right-side panel** on wide screens, with the URL
  updated (`/knowledge/:documentId`), and as a full page on narrow screens. Browser back closes the
  panel.

### Routes

All in-app routes are under the workspace slug, so a link always names its workspace.

```text
/login                      /signup              /invite?token=…          /forgot-password
/session-expired            /403                 /404
/w/:slug                    → Overview
/w/:slug/ask
/w/:slug/knowledge          (?trust=flagged|clean|approved|quarantined|unscreened)
/w/:slug/knowledge/review   (tenant:update)
/w/:slug/knowledge/:documentId
/w/:slug/activity           (audit:read; filters in the query string)
/w/:slug/settings/profile
/w/:slug/settings/workspace (tenant:read to view, tenant:update to edit)
/w/:slug/settings/members   (members:read; invitations need members:manage)
/w/:slug/settings/api-keys  (apikeys:manage)
/w/:slug/settings/models    (gateway:use)
```

- **Slug not matching the session.** If `:slug` isn't the session's workspace, the shell offers
  "Switch to <name>?" when the user is a member, and the 404 page otherwise. It never switches
  silently, because switching revokes the session.

### Responsive navigation

| Width | Sidebar | Detail panels |
|---|---|---|
| ≥ 1280 px | Expanded (240 px) | Side panel (480 px) |
| 1024–1279 px | Collapsible to a 64 px icon rail (remembered per browser) | Side panel overlays content |
| 768–1023 px | Icon rail | Full-page detail |
| < 768 px | Hidden; hamburger opens a drawer | Full page; the citation panel becomes a bottom sheet |

### Role-based visibility (summary)

Gating uses the `permissions[]` list from `/v1/me`, never role names.

| UI element | Shown when |
|---|---|
| Upload, Delete, Retry ingestion, Re-index (one document) | `documents:write` |
| Review tab, Approve/Quarantine, Re-index workspace, Workspace settings edit, quality opt-in | `tenant:update` |
| Model tier picker; Settings → Models | `gateway:use` (otherwise answers use the default model) |
| Activity | `audit:read` |
| Members: invite, change role, remove; Invitations | `members:manage` |
| API keys | `apikeys:manage` |
| Everything else in MVP | any member (`tenant:read`, `documents:read`, `chat:use`) |

The backend remains authoritative. A hidden control is a convenience, and every action still
handles 403.
