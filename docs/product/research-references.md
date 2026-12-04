# Research references (G2.14)

**Method.** Official product documentation was consulted on 2026-11-26.
- **Opened:** pages that were fetched and read.
- **Search result:** pages seen only in search results and not opened. Claims resting on them are
  weaker.
- Nothing here copies another product's UI or branding. We take interaction *patterns* and say what
  to avoid.

## Products in the same space

### Glean
- **Does well:** permission-aware answers; mature citation UX.
- **Useful patterns:**
  - Numbered citation markers right after the claim; hovering shows context.
  - A "View sources" list.
  - Source preview before jumping out.
  - Deep-linked citations that highlight the cited passage (beta, depends on the connector).
  - Feedback option "Used incorrect citation or source".
  - No markers at all when nothing was retrieved.
- **Admin:** per-source sync phase, items-synced counts, and health alerts.
- **For Nexus:** the hover, preview and highlight flow maps directly onto our `char_start` and
  `char_end` offsets. Nexus can always highlight the exact span.
- **Avoid:** connector sprawl, enterprise "work AI" agent positioning, and federated search.
- **Sources:**
  - [Glean citations (opened)](https://docs.glean.com/user-guide/assistant/glean-chat/glean-chat-citations/glean-citations)
  - [Connector monitoring (search result)](https://docs.glean.com/connectors/connectors-monitoring)
  - [Connectors (search result)](https://docs.glean.com/connectors/connectors-power-glean)

### Onyx (formerly Danswer)
- **Does well:** self-hostable enterprise search and chat with operational admin pages.
- **Useful patterns:**
  - A source panel split into **Cited Sources** and **Found/More** (retrieved but not cited).
  - An admin **Indexing Status** table (status, document count, last indexed, manual re-run).
  - Admin-gated model controls (hide reasoning and temperature).
  - Document Sets scoped to groups.
  - Incognito chats that aren't saved.
- **For Nexus:** the cited-versus-retrieved split (our `cited` flag); the indexing table (our
  ingestion status); admin-gated model control (our quality opt-in).
- **Avoid:** deep research, code interpreter, image generation, memory, MCP or OpenAPI tools, and
  broad permission syncing.
- **Sources:**
  - [Chat (opened)](https://docs.onyx.app/overview/core_features/chat)
  - [Document sets (opened)](https://docs.onyx.app/admins/managing_features/document_sets)
  - [Connectors (search result)](https://docs.onyx.app/admins/connectors)

### Dify
- **Does well:** knowledge-base tooling for operators: visible chunking and indexing settings,
  **retrieval testing** (type a question, see which chunks come back), and per-chunk
  enable/disable.
- **For Nexus:** an admin retrieval-test page is cheap for us, because `POST /v1/rag/query` already
  has `mode: "retrieve"`.
- **Avoid:**
  - **Optional citations.** In Dify they are an add-on feature toggle; evidence must never be
    optional in Nexus.
  - The visual workflow builder, the app marketplace and the provider marketplace.
- **Not verified:** how Dify displays citations to end users.
- **Sources:**
  - [Knowledge base (opened)](https://docs.dify.ai/en/guides/knowledge-base/readme)
  - [Retrieval test and citation (search result; returned 404 when fetched)](https://docs.dify.ai/guides/knowledge-base/retrieval-test-and-citation)
  - [Forum: citation toggle (search result)](https://forum.dify.ai/t/why-citation-and-attribution-toggle-does-not-appear-in-my-add-feature-panel/318)

### AnythingLLM
- **Does well:** local-first workspaces.
- **Useful patterns:**
  - **Query mode** answers only from documents and says so when nothing relevant exists.
  - Similarity-threshold presets.
  - A Manager role that manages content but not infrastructure.
- **For Nexus:** Nexus is query mode by construction (`insufficient_evidence`, `no_evidence`).
  Make those states first-class.
- **Avoid:**
  - Agent mode as the default and `@agent` syntax.
  - Document pinning: it bypasses retrieval and weakens the evidence trail.
  - Cross-workspace document sharing, which conflicts with strict isolation.
- **Sources:**
  - [Chat modes (opened)](https://docs.anythingllm.com/features/chat-modes)
  - [Security and access (opened)](https://docs.anythingllm.com/features/security-and-access)
  - [Changelog v1.11.2 (search result)](https://docs.anythingllm.com/changelog/v1.11.2)

### LibreChat
- **Does well:** admin-controlled model presets ("Model Specs"): a label, description, icon and
  group; a default for new chats; hidden specs; and enforcement that turns off raw model and
  parameter controls.
- **For Nexus:** show **named tiers** ("Fast (default)", "Quality (slower)") with descriptions
  instead of raw Ollama ids. Show Quality only where the workspace enabled it.
- **Avoid:** many endpoints, parameter panels, presets and artifacts. That chat-app surface
  dilutes the knowledge focus.
- **Not verified:** LibreChat's RAG citation UI.
- **Sources:**
  - [Model specs (opened)](https://www.librechat.ai/docs/configuration/librechat_yaml/object_structure/model_specs)
  - [Features (opened)](https://www.librechat.ai/docs/features)

## Design and interaction references

### Linear
- **Patterns:**
  - Workspace switcher at the top left; workspace slug in the URL.
  - **Cmd/Ctrl+K** command menu; a keyboard shortcuts panel.
  - Saved views.
  - A **Triage** inbox that reviews items before they enter the workflow.
- **For Nexus:** the trust review queue is a triage inbox (flagged, then approve or quarantine),
  and the command menu covers navigation and workspace switching.
- **Avoid:** its branding and colours, and project-management concepts (cycles, nested teams).
- **Sources:**
  - [Conceptual model (opened)](https://linear.app/docs/conceptual-model)
  - [Navigating Linear (search result)](https://linear.app/enablement/guide/navigating-linear)
  - [Command menu changelog (search result)](https://linear.app/changelog/2019-12-18-new-command-menu)

### Vercel (Geist design system)
- **Patterns:**
  - **Status dots** with sentence-case states (Queued, Building, Ready, Error), not
    "Status: Ready".
  - **Badges** for short static metadata. Actionable values are buttons or links, not badges.
  - **Empty-state variants:** blank slate, no results, permission denied, and an error state with
    a copyable request id and "Try again".
  - At most one primary and one secondary action, verb-plus-noun labels, no auto-launched tours,
    and `aria-live` on filtered regions.
- **For Nexus:** status dots for ingestion; badges for trust levels; a permission empty state; and
  error states showing `X-Request-ID`.
- **Avoid:** Vercel's logo and identity, and copying Geist components (check the licence). Adopt
  the principles only.
- **Sources:**
  - [Geist introduction (opened)](https://vercel.com/geist/introduction)
  - [Empty state (opened)](https://vercel.com/geist/empty-state)
  - [Status dot (search result)](https://vercel.com/geist/status-dot)

### Raycast
- **Patterns:**
  - **Action panel:** Enter runs the primary action; Cmd/Ctrl+K lists every action for the selected
    item, grouped with shortcuts. Esc goes back. Destructive actions are shown in red.
  - "Regenerate with model…" in AI chat.
- **For Nexus:** a per-document action panel (Approve, Quarantine, Re-index, Delete, Copy id), and
  "Ask again with the Quality model" on an answer.
- **Avoid:** automatic model routing, which hides which model answered and matters for audit; and
  launcher or extension-store scope.
- **Sources:**
  - [Action panel (opened)](https://manual.raycast.com/action-panel)
  - [AI chat (search result)](https://manual.raycast.com/ai/chat)

## What Nexus adopts (decisions taken in the other documents)

1. **Citations:** inline `[S1]` chips with a hover excerpt, and a side source panel.
   - Opening a document highlights the exact character span. Offsets exist; the text endpoint is
     BD-3.
2. **The source panel separates "Cited in answer" from "Also retrieved"** (`citation.cited`).
3. **Explicit evidence states** (`insufficient_evidence`, `no_evidence`) are never hidden. There is
   no general-knowledge fallback.
4. **A trust review queue modelled on triage:** `GET /v1/documents?trust=flagged`, with approve or
   quarantine actions.
5. **Status dots and badges.** Ingestion state uses dots. Trust level uses badges, on document rows
   *and* on every citation.
6. **Keyboard:** a Cmd/Ctrl+K command menu, per-item action menus, and a shortcuts panel (`?`).
7. **Workspace switcher at the top left;** the workspace slug is always visible in the header.
8. **Named model tiers,** with Quality shown only when available. Every answer is labelled with the
   model that produced it.
9. **"Ask again with Quality"** as a per-answer action. There is no auto-routing.
10. **The Knowledge Base table** is an indexing-status view: status, chunks, trust, updated time,
    error and actions.
11. **Admin retrieval test** ("Sources only" mode), part of Ask, using `mode: "retrieve"`.
12. **Empty states:** one primary action; permission-denied and error variants show the request id.

**Where Nexus differs from all five:**
- trust screening for injection attempts, visible to users;
- evidence spans on every answer;
- controlled, auditable model choice with no auto-routing;
- local inference by default, with an always-visible "Local inference" indicator and no connector
  or web-search sprawl.
