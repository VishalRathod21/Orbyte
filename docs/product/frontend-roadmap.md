# Frontend roadmap (G2.14)

The proposed roadmap was adjusted to the real API dependencies:
- **Every MVP milestone (G2.15–G2.19) runs on endpoints that exist today.**
- **Assistants moved out of G2.18:** there is no backend (BD-4).
- **Conversations, streaming and document preview** need backend milestones first (BD-1, BD-2,
  BD-3), scheduled after the MVP as **B-milestones**.

## Overview

| Milestone | Scope | Backend dependencies |
|---|---|---|
| **G2.15** ✓ (done; see [docs/frontend.md](../frontend.md)) | Foundation, authentication, application shell | none (existing `/v1/auth/*`, `/v1/me`, `/v1/invitations/accept`) |
| **G2.16** ✓ (done; see [docs/frontend.md](../frontend.md#knowledge-base-and-overview-g216)) | Knowledge Base and Overview | none (`/v1/documents*`, `/v1/audit-log` for Overview activity) |
| **G2.17** ✓ (done; see [docs/frontend.md](../frontend.md#ask-g217)) | Ask: questions, answer states, citations, model tiers | none (`/v1/rag/query`, `/v1/llm/models`) |
| **G2.18** ✓ (done; see [docs/frontend.md](../frontend.md#settings-and-activity-g218)) | Settings and Activity | none (`/v1/tenant`, `/v1/members*`, `/v1/roles`, `/v1/invitations*`, `/v1/api-keys*`, `/v1/audit-log`) |
| **G2.19** ✓ (done; see [docs/deployment.md](../deployment.md)) | End-to-end integration, security hardening, deployment (`web` service) | none |
| **G2.20** ✓ (done; see [docs/frontend.md](../frontend.md#landing-page-and-motion-g220)) | Public landing page and motion system | none |
| B-1 (after MVP) | Conversations and SSE streaming with server-side cancel | backend: BD-1, BD-2 |
| B-2 | Document text and chunk endpoint; highlighted citation spans | backend: BD-3 |
| B-3 | Workspace stats and document search; public client configuration | backend: BD-9, BD-6 |
| B-4 | Assistants (saved configurations) | backend: BD-4 |
| B-5 | Usage and evaluation dashboards; session management; password reset | backend: BD-10, BD-11, BD-12, BD-5 |

## G2.15: Frontend foundation, authentication and shell

- **Scope:**
  - Vite, React and TypeScript project in `frontend/`.
  - Tailwind tokens (dark and light); shadcn/ui primitives.
  - The API client, `ApiError` and the error-copy map.
  - Generated `schema.d.ts`.
  - Token store, single-flight cross-tab refresh, `SessionProvider`, guards.
  - Pages: Login, Signup (with closed-registration handling), Accept invitation, Forgot password
    (informational), Session expired, 403, 404.
  - App shell: sidebar, header, workspace switcher (switch-tenant), user menu, theme, command menu
    (navigation only), shortcuts panel, degraded and offline banners.
  - Empty placeholder pages for the routes, each saying "Coming in G2.16"-style messages; nothing
    fake.
- **Dependencies:** Node 20 (present: v20.10.0); npm packages listed in
  [frontend-architecture.md](frontend-architecture.md), installed in G2.15 only.
- **Deliverables:**
  - `frontend/` app;
  - `npm run dev`, `build`, `test`, `lint` and `typecheck`;
  - a Vite dev proxy to the host-run API;
  - `docs/frontend.md` (how to run).
- **Acceptance criteria:**
  - Login, refresh and logout work against the real API (host-run, `NEXUS_AUTH_COOKIE_SECURE=false`
    for development).
  - No token in any storage; checked by a test that inspects `localStorage`, `sessionStorage` and
    cookies after login.
  - Two tabs stay signed in across several refresh cycles: no reuse revocation, in a Playwright
    test with a shortened access TTL.
  - Switching workspace clears data and moves other tabs.
  - Permission-gated navigation follows `/v1/me` permissions (Activity hidden for members).
  - Keyboard: everything in the shell is reachable, with a visible focus ring; axe finds no serious
    violations.
- **Tests:**
  - unit tests for the client, refresh and guards;
  - component tests for the auth pages (all error states via MSW);
  - Playwright for login, logout, expiry and switching.
- **Risks:**
  - Cross-tab refresh races. Mitigation: Web Locks, plus a dedicated end-to-end test.
  - Cookie names differ between development and production (`nexus_*` versus `__Secure-`/`__Host-`).
    Mitigation: read both.

## G2.16: Knowledge Base and Overview

- **Scope:**
  - Document table: status dots, trust badges, trust filter (server), name and status filters
    (client), "Load more".
  - Upload dialog and drag and drop: client validation, XHR progress, parallel limit 2.
  - Polling.
  - Detail panel: summary, processing, index status, trust, delete.
  - Retry ingestion; re-index one.
  - Review tab: flagged and quarantined lists, approve and quarantine with confirmation, J/K/A/Q
    shortcuts.
  - Workspace re-index dialog (paged loop).
  - Overview: tiles from loaded pages, recent documents, recent activity (audit), checklist.
- **Dependencies:** G2.15.
- **Acceptance criteria:**
  - Upload of `.txt`/`.md` (including several files) shows progress, then Queued, Processing,
    Ready without reload.
  - Every backend upload error is shown per file.
  - Flagged documents appear in Review; approve and quarantine change the badge and the audit log.
  - Viewers see no write actions; members see no review actions; the backend still refuses them
    when forced (end-to-end).
  - Counts are labelled honestly ("≥ N") when not all pages are loaded.
- **Tests:**
  - component tests for each table, dialog and panel state;
  - polling-interval unit test;
  - Playwright for journeys 3, 4, 7 and 8, and the permission matrix.
- **Risks:**
  - Polling load with many processing documents. Mitigation: poll the list (one request), back
    off, pause in hidden tabs.
  - No server-side search (BD-9). Mitigation: label client filtering clearly.

## G2.17: Ask, citations and model tiers

- **Scope:**
  - Ask page: composer, model tier picker (`/v1/llm/models`), "Sources only", sources limit.
  - Turn rendering for every `answer.status` and `reason`; `unsupported_sentences` note.
  - Citation chips; Sources panel (cited and also retrieved, trust badges, flags); retrieval
    footer.
  - "Ask again with Quality".
  - The `useAsk` state machine with timed phases and client-side Stop.
  - In-memory session history; per-code error turns.
- **Dependencies:** G2.15. The documents from G2.16 help the Playwright fixtures.
- **Acceptance criteria:**
  - Every answer shows its evidence state, model and latency. No answer renders without the
    Sources panel data.
  - Each error code in the contract has a tested message.
  - 429 or 403 on Quality never falls back automatically; the user is offered Fast.
  - Answer text and excerpts are rendered as text (an XSS test with `<img onerror>` in a
    document).
  - Screen-reader announcement when an answer is ready.
- **Tests:**
  - unit tests for citation parsing and the `useAsk` state transitions (including Stop);
  - component tests with MSW for each status and reason and error;
  - Playwright for journeys 5, 6 and 9 (the fake model provides deterministic answers).
- **Risks:**
  - Quality-model latency of 10–30 s feels broken. Mitigation: an explicit expectation note,
    elapsed timer and Stop.
  - Users expect persistent chat. Mitigation: label "This session"; B-1 next.

## G2.18: Settings and Activity

- **Scope:**
  - Settings: Profile (password change); Workspace (name; quality toggle with GET, merge, PATCH;
    external status); Members (role change within rank, remove, invitations with the one-time link
    dialog); API keys (create with the one-time secret dialog, revoke); Models (read-only);
    Security (sign out).
  - Activity: audit log table with filters, row expansion and the request-id copy.
- **Dependencies:** G2.15.
- **Acceptance criteria:**
  - One-time secrets and tokens are never re-displayable or cached (checked in tests).
  - Role pickers offer only ranks at or below the caller's own.
  - Self-change and last-owner cases are explained.
  - The quality toggle preserves other settings keys; a test with an existing unrelated key.
  - Activity is hidden for roles without `audit:read`.
- **Tests:** component tests per settings section; Playwright for journeys 9 (toggle) and 10.
- **Risks:**
  - `PATCH /v1/tenant` replaces all settings (BD-8). Mitigation: GET, merge, PATCH, then refetch;
    document the last-writer-wins behaviour.

## G2.19: End-to-end integration, security, testing and deployment

> **Done.** Outcome against the criteria below:
> - The journeys pass end to end against the production build behind nginx.
> - The CSP has no `unsafe-inline` or `unsafe-eval`. One refinement: the HTML document carries a
>   per-response style nonce for the dialog scroll lock ([security-headers.md](../security-headers.md)).
> - Cookies are `Secure` behind TLS; no secrets or content in browser storage.
> - `web` uses 21 MiB of memory (workstation). Initial JavaScript is 168.3 kB gzipped.
> - LCP was not measured. Laptop validation was not run.

- **Scope:**
  - `web` Compose service: a pinned static server serving `dist/` and reverse-proxying `/v1` to the
    API on the same origin; security headers (CSP and others).
  - Full Playwright suite on Compose with the fake model.
  - Accessibility audit (axe plus manual keyboard and screen-reader pass).
  - Performance budget (initial JS under 250 KB gzipped, LCP under 2 s on the workstation).
  - Dependency audit; documentation (`docs/frontend.md`, operations additions).
- **Dependencies:** G2.15–G2.18. The static server image choice and pull need approval at that
  point.
- **Acceptance criteria:**
  - All journeys 1–10 pass end to end.
  - The CSP has no `unsafe-inline` or `unsafe-eval`.
  - Cookies are `Secure` behind TLS.
  - No secrets or content in browser storage.
  - The memory footprint of `web` is measured.
  - Laptop validation is reported only if run on the laptop.
- **Risks:**
  - The CSP versus shadcn/Tailwind inline styles. Mitigation: build-time CSS only; verify in G2.15
    already.
