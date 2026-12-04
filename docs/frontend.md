# Frontend (G2.15–G2.20)

The Nexus console is a static React single-page app in `frontend/`. It is served from the same
origin as the API, which is required because the API has no CORS and its cookies are
`SameSite=Strict` ([ADR-0036](adr/0036-frontend-architecture.md)).

- **Product and architecture specification:** [docs/product/](product/README.md).
- **Built so far:**
  - G2.15: the foundation, design tokens, API client, session handling, authentication screens
    and the application shell;
  - G2.16: the Overview and the Knowledge Base (documents, upload, processing status, detail
    panel, trust review, re-index, delete). See
    [Knowledge Base and Overview](#knowledge-base-and-overview-g216).
  - G2.17: Ask (questions, every answer state, citations and sources, model selection, Stop).
    See [Ask](#ask-g217).
  - G2.18: Settings and Activity. See [Settings and Activity](#settings-and-activity-g218).
  - G2.19: route-level code splitting, the production web server and its security policy,
    and the suite running against the production build. See
    [Production build](#production-build-g219) and [deployment.md](deployment.md).
  - G2.20: the public landing page and its motion system. See
    [Landing page and motion](#landing-page-and-motion-g220).
  - G3: the visual redesign (tokens, type scale, shell, every screen, the landing page). See
    [product/design-redesign-audit.md](product/design-redesign-audit.md) and
    [reports/design-redesign/](reports/design-redesign/README.md).
- **No placeholder pages remain.** Where the backend lacks a capability, the page says so.

## Stack

| Concern | Choice |
|---|---|
| Language and build | TypeScript (strict), Vite 6, React 18 |
| Routing | React Router 7 in library (data-router) mode: `createBrowserRouter` |
| Server state | TanStack Query 5 |
| Styling and components | Tailwind CSS 3 with CSS-variable tokens; shadcn-style components on Radix UI; cmdk; lucide-react |
| Forms | react-hook-form with zod 4 |
| API types | openapi-typescript, generated from the backend's OpenAPI document |
| Tests | Vitest, Testing Library and axe-core (unit and integration); Playwright with @axe-core/playwright (end to end) |
| Lint and format | ESLint 9 (typescript-eslint strict, jsx-a11y, react-hooks), Prettier |

**Not used:**
- **Next.js, a backend-for-frontend, Zustand or Axios:** see ADR-0036.
- **MSW:** the tests use an in-memory fake of the identity API, `src/test/fakeBackend.ts`, which
  models refresh rotation and reuse detection, so no request-mocking library is needed.

## Setup and commands

Requirements: Node 20.10 or newer (npm 10). Install with `cd frontend && npm ci`.

The repository's `.npmrc` sets `legacy-peer-deps`, because npm 10.2 (bundled with Node 20.10)
crashes on this dependency tree with "reading 'edgesOut'". The peer dependencies are declared
explicitly, and `npm ls` reports no invalid or missing peers.

| Command | What it does |
|---|---|
| `npm run dev` | Vite on `http://127.0.0.1:5173`, proxying `/v1`, `/healthz`, `/readyz` and `/.well-known` to the API |
| `npm run build` | Typecheck, then a production build into `dist/` |
| `npm run size` | Bundle report and budget check of `dist/` (see [Production build](#production-build-g219)) |
| `npm run typecheck` | `tsc -b --noEmit` |
| `npm run lint` | ESLint with zero warnings allowed |
| `npm run format` / `format:check` | Prettier |
| `npm test` | Vitest (unit and integration) |
| `npm run test:e2e` | Playwright end-to-end tests against a running API (see below) |
| `npm run openapi:types` / `openapi:check` | Regenerate or verify `src/api/schema.d.ts` from `openapi.json` |

### Regenerating the API types

The API disables `/openapi.json` outside development, so the document is exported offline
without starting the app:

```bash
uv run --project backend python scripts/export_openapi.py frontend/openapi.json
cd frontend && npm run openapi:types
```

`openapi.json` and `schema.d.ts` are committed. `openapi:check` fails when they drift apart.

### Environment variables

| Variable | Where | Default | Purpose |
|---|---|---|---|
| `NEXUS_API_PROXY_TARGET` | `frontend/.env.local` or the shell (read by `vite.config.ts` only) | `http://127.0.0.1:8080` | Where the dev server proxies API paths |
| `PLAYWRIGHT_CHANNEL` | shell | `msedge` | Installed browser for end-to-end tests (`chrome` also works) |
| `NEXUS_E2E_BASE_URL` | shell | unset (Vite dev server) | Run the browser tests against a deployed `web` server, for example `https://localhost:8443` |
| `NEXUS_E2E_TLS_INSECURE` | shell | unset | `1` accepts a certificate from a private CA (local production-like runs) |
| `NEXUS_E2E_DEV_HOOKS` | shell | `1` on the dev server, `0` with a base URL | Whether the build under test has the test hooks (`e2e` build mode) |
| `NEXUS_E2E_BROWSERS` | shell | unset (installed Edge only) | Comma-separated `edge`, `chromium`, `firefox`: each becomes a Playwright project. Chromium and Firefox need `npx playwright install chromium firefox` (a download) |
| `NEXUS_E2E_REAL_MODEL` | shell | unset | `1` when the answer model is a real one; the journey then records answer states without asserting on wording |

- **Nothing reaches the browser bundle.** The app reads no `VITE_*` variables and contains no
  configuration or secrets.

The dev API needs these settings (process environment; `.env` doesn't have to change):

| Setting | Value | Why |
|---|---|---|
| `NEXUS_AUTH_COOKIE_SECURE` | `false` | No TLS in development, so cookies are named `nexus_refresh` and `nexus_csrf` |
| `NEXUS_AUTH_ALLOWED_ORIGINS` | `http://127.0.0.1:5173` | Browsers send `Origin` on refresh and logout, and the CSRF check rejects origins not on the list |
| `NEXUS_SIGNUP_ENABLED` | `true` | Only if you want the signup form to work; otherwise the form shows "Registration is closed" |

### End-to-end tests

The Playwright suite drives the real API through the Vite proxy, using the installed Microsoft
Edge (no browser download). Prerequisites:

1. An API on `127.0.0.1:8080` with the development settings above.
2. `NEXUS_ACCESS_TOKEN_TTL_SECONDS=60`, so refresh cycles happen during the run.
3. Generous rate limits, because the suite creates accounts:
   - `NEXUS_RATE_LIMIT_SIGNUP_PER_HOUR=1000`
   - `NEXUS_RATE_LIMIT_LOGIN_IP_PER_MINUTE=1000`
   - `NEXUS_RATE_LIMIT_INVITATION_ACCEPT_PER_WINDOW=1000`

- **Session tests** (`auth`, `cross-tab`, `shell`, `workspace`) need only Postgres (migrated) and
  Redis.
- **Knowledge Base tests** (`knowledge.spec.ts`) upload documents and wait for real ingestion, so
  they need the whole `app` profile: storage, broker, Qdrant, the API and the ingest worker.
  - Qdrant is not reachable from the host, so the API and worker must run in Compose.
  - `NEXUS_EMBEDDING_PROVIDER=fake` (allowed in the `local` environment only) avoids the model
    download; storage, queueing, screening and vector indexing still run for real.
  - Set `NEXUS_E2E_SCREENSHOTS=<folder>` to save screenshots of the main screens.

- **Test data:** each run creates its own accounts and workspaces through the public API; email
  addresses use `example.com`, because `EmailStr` rejects reserved names such as `.test`.
- **Dev hooks:** the suite uses a few development-only diagnostics on `window.__nexusDev`
  (`src/app/devHooks.ts`).
  - They are installed by the dev server and by the `e2e` build mode
    (`vite build --mode e2e`, or the web image's `BUILD_MODE=e2e`), which exists so the whole
    suite can run behind the production web server. An `e2e` image is labelled
    `ai.nexus.web.build-mode=e2e` and must never be deployed.
  - They expose counters, cache keys and controls; never token values.
  - The production build doesn't contain them: `npm run size` fails the build if `__nexusDev`
    is found in `dist/`, and the browser suite asserts their absence on the production image.

#### Against the production web server

The same suite runs against the `web` service (nginx, TLS, Secure cookies, CSP):

```bash
NEXUS_E2E_BASE_URL=https://localhost:8443 NEXUS_E2E_TLS_INSECURE=1 npm run test:e2e
```

- `tests/e2e/target.ts` holds the differences: base URL, cookie names
  (`__Secure-nexus_refresh`, `__Host-nexus_csrf` behind TLS) and whether hooks exist.
- `tests/e2e/production.spec.ts` runs only in this mode: response headers on real
  navigations, lazy chunks and caching, deep links and reloads of every route, a tour that
  fails on any CSP violation or console error, accessibility of the built app, cookies and
  storage, isolation after a workspace switch, and the complete user journey.
- Two stacks were used in G2.19 ([deployment.md](deployment.md)):
  - the unmodified production image and `NEXUS_ENV=production`, with the real embedding model
    and a real local answer model, for `production.spec.ts`;
  - the `e2e` image with the backend's fake embedder and fake model (`NEXUS_ENV=local`, since
    production refuses the fakes), for the whole suite.

## Authentication

Backend contract (`backend/src/nexus/modules/identity`):

| Item | Behaviour |
|---|---|
| Access token | EdDSA JWT in the JSON body; 15 min by default; carries `sid` (session) and `tid` (workspace) |
| Refresh token | HttpOnly `SameSite=Strict` cookie on `/v1/auth`. **Each refresh rotates it; presenting a rotated token revokes the whole session** (no grace window) |
| CSRF | Double submit: `X-CSRF-Token` must equal the JS-readable CSRF cookie (rotated on every refresh), and `Origin` must be allowed |
| Workspace switch | Opens a new session and revokes the old one |

Frontend rules:

- **Storage.**
  - The access token and the CSRF token live in module memory (`src/auth/tokenStore.ts`).
  - Nothing auth-related is written to `localStorage`, `sessionStorage`, IndexedDB, URLs or
    readable cookies.
  - ESLint forbids `sessionStorage` and IndexedDB, and allows `localStorage` only in the two
    preference modules (theme, sidebar).
  - Tests check every store after sign-in.
- **The refresh cookie is never read.** JavaScript reads only the CSRF cookie, which the backend
  makes readable by design.
- **Page load:** if a CSRF cookie exists, refresh, then `GET /v1/me`. Without one, show sign-in
  directly (no network call).
- **Proactive refresh** happens before expiry: 60 s early, or a quarter of the lifetime for short
  tokens.
  - Failures caused by the network, 429 or 503 retry with backoff (5, 15, 30, 60 s) and show
    "Can't reach Nexus to renew your session".
  - A tab that becomes visible catches up: if the CSRF cookie is gone, it treats the session as
    ended elsewhere; if the token is near expiry, it refreshes.
- **401 on an API call:** refresh once (single flight), then retry once. A second 401 ends the
  session. The retry is skipped if another caller already refreshed during the request.
- **Session end:**
  - A 401 or 403 from the refresh endpoint is final, and is never retried, because retrying is
    exactly what reuse detection punishes.
  - Memory and the query cache are cleared; the user lands on `/session-expired?next=…` (or
    `/login` after a logout).
- **Logout** clears local state even when the server can't be reached, and says so honestly in a
  toast.
- **Redirects:** `?next=` accepts only `/w/<slug>/…` paths. It rejects absolute,
  protocol-relative, backslash, encoded-slash and control-character inputs
  (`src/lib/safeRedirect.ts`).
- **Invitation links:** the token is moved into memory and removed from the address bar and
  history as soon as the page opens. It is never displayed. A reload needs the link again.
- **Signup:** always reachable. A 404 means "Registration is closed" (there is no public
  configuration endpoint, BD-6).
- **Forgot password:** informational only (no API, BD-5).

## Cross-tab refresh coordination

**The problem.** Every tab shares one refresh cookie. If two tabs refresh at the same time, both
present the same token, and the second is a reuse, which revokes the session.

**The protocol** (`src/auth/coordinator.ts`, `mutex.ts`, `channel.ts`):

1. **One exclusive lock.** Every request that presents or replaces the refresh cookie (refresh,
   login, signup, invitation accept, switch, logout) runs inside the Web Lock `nexus-session`.
2. **Each tab refreshes for itself, one at a time.** Inside the lock a tab reads the current CSRF
   cookie and refreshes with the cookie the previous holder left behind. A rotated token is never
   presented twice.
3. **Single flight within a tab.** Concurrent callers, such as several simultaneous 401s, share
   one refresh.
4. **Tokens are never broadcast.** `BroadcastChannel("nexus-session")` carries only an event type
   (`refreshed`, `session-changed`, `logged-out`, `ended`, plus `hello`, `here` and `takeover` in
   single-tab mode), the sender's random tab id, and for `session-changed` the target workspace
   id.
   - Messages are validated field by field (`parseSessionMessage`); malformed messages and
     unknown types are dropped, and unknown fields are stripped.
   - A tab that needs a token gets its own by refreshing.
   - **This corrects G2.14,** which proposed broadcasting the access token.
5. **No dependence on messages.** A lost or late message only delays a tab:
   - a replaced session shows up as a new `sid` on that tab's next refresh;
   - a revoked one shows up as a 401;
   - a logout shows up as a missing CSRF cookie when the tab becomes visible.

**Failure behaviour:**

| Situation | Result |
|---|---|
| Tab closes or crashes while holding the lock | The browser releases the lock; the next tab proceeds (verified in Edge) |
| Lock never becomes free | The waiter gives up after 30 s (`LockTimeoutError`, transient). The holder's own requests time out after 20 s |
| Refresh refused (401 or 403) | The session ends in this tab, and `ended` is broadcast; other tabs end without a network call |
| A page is left (reload, closed tab) while its renewal is in flight | **Handled since G2.19**, see below. Before, the session was lost: either the rotated cookie never reached the browser, or the next page renewed with the token the orphaned request was rotating |
| Refresh storm (a bug or a loop) | At most 8 refresh requests per tab per minute; beyond that the refresh is refused as transient, never as a sign-out |
| No Web Locks (old browser, or plain HTTP from a non-localhost address, where browsers hide `navigator.locks`) | **Single-tab mode** (`tabGuard.ts`): one tab is active; others show "Nexus is open in another tab", with a takeover button. Never a silent fallback to unsafe concurrent refresh |
| Neither Web Locks nor BroadcastChannel | "This browser isn't supported"; no session is started |

### Pages left during a renewal (G2.19)

Every page load renews the session (the access token lives in memory only), and the server
revokes a session whose old refresh token is presented again, with no grace period. A Web Lock
ends with its page, so two quick reloads were enough to sign a user out. Found by the production
test run, reproduced on demand (25 interrupted page loads), and fixed in the client in two parts:

1. **The request outlives its page.** Every cookie-rotating request is sent with `keepalive`,
   so the browser finishes it and stores the rotated cookie even when the page is gone.
2. **The next renewal waits for it.** Each such request records its start time under
   `nexus.session.renewing` in `localStorage` and removes the record when its response arrives
   (`src/auth/renewalMarker.ts`). A record that is still there, seen by a tab that holds the
   lock, belongs to a request whose page is gone. The renewal then waits until the CSRF cookie
   changes (it is reissued with every rotation) or 2 seconds have passed since that request
   started (`ORPHANED_RENEWAL_WAIT_MS`), and only then renews.

- **The record is a timestamp and nothing else.** It is the single use of `localStorage` beyond
  UI preferences; the storage tests allow exactly that key and require its value to be digits.
- **Cost.** None in normal use. After an abandoned renewal, the next page start may wait up to
  2 seconds.
- **What remains.** If the orphaned request takes longer than 2 seconds to complete (a very slow
  connection), the old failure can still happen. Closing that for good needs the backend to
  accept the immediately preceding refresh token for a few seconds (BD-13 in
  [api-contract.md](product/api-contract.md)); the client can't do more.
- **Tests.** `coordinator.test.ts` ("a renewal left behind by a page that is gone", `keepalive`)
  and `auth.spec.ts` ("leaving a page while it is still starting never costs the session").

## Workspaces across tabs

- **One browser profile holds one workspace,** because the refresh cookie is shared. Every in-app
  URL carries the slug (`/w/:slug/…`).
- **The URL must match the session.**
  - A slug the user is a member of offers an explicit "Switch to …?"; it is never switched
    silently, because switching revokes the session.
  - Any other slug answers 404.
- **Switching** calls `POST /v1/auth/switch-tenant` under the lock and broadcasts
  `session-changed`.
  - Other tabs refresh for themselves, receive the new session, and move to `/w/<new-slug>` with
    a "Switched to … in another tab" notice.
  - If two tabs switch at once, the lock serializes them. The second tab's stale token gets 401;
    it adopts the current session and retries its own choice once. Both tabs end in the later
    choice, with one live session. A tab may briefly pass through the other tab's workspace first.
- **Cache isolation:**
  - The token store's epoch changes with every new session (switch, sign-in, sign-out, any tab).
    On each change all queries are cancelled and the whole TanStack Query cache is cleared before
    anything re-renders (`src/auth/runtime.ts`).
  - Query keys start with `["t", tenantId]` or `["session", sessionId]`.
  - The API client drops any response that started under an older epoch (`stale`). It also never
    replays an old workspace's request with the new session's token after a 401.

## Knowledge Base and Overview (G2.16)

Code: `src/features/knowledge/` and `src/features/overview/`. Everything shown comes from an API
response; where the backend has no API (document text, search, exact counts, usage), the screen
says so or leaves the element out.

### Endpoints used

| Screen or action | Endpoint | Permission |
|---|---|---|
| Document table, review queues, flagged count | `GET /v1/documents?limit&cursor&trust` | `documents:read` |
| Overview counts | the same list, up to 5 pages of 100 | `documents:read` |
| Detail panel | `GET /v1/documents/{id}` | `documents:read` |
| Upload | `POST /v1/documents?filename=` (raw body) | `documents:write` |
| Delete | `DELETE /v1/documents/{id}` | `documents:write` |
| Retry processing | `POST /v1/documents/{id}/ingestion` | `documents:write` |
| Check index | `GET /v1/documents/{id}/index-status` | `documents:read` |
| Re-index one | `POST /v1/documents/{id}/reindex` | `documents:write` |
| Approve, quarantine | `POST /v1/documents/{id}/trust` | `tenant:update`, user sessions only |
| Re-index workspace | `POST /v1/documents/reindex` (paged) | `tenant:update`, user sessions only |
| Recent activity | `GET /v1/audit-log?limit=5` | `audit:read` |

### Upload

- **Helper:** `src/api/upload.ts` (`DocumentUploader`). It uses XMLHttpRequest, because `fetch`
  reports no upload progress, and follows the API client's session rules: bearer token from
  memory, one refresh and one retry on 401, and a response is dropped if the workspace changed
  meanwhile.
- **Queue:** `uploadManager.ts`, owned by the app shell, so transfers continue while the user
  moves between pages. Leaving the site during a transfer asks for confirmation.
  - Files are checked first (`src/lib/documentFiles.ts`, mirroring the backend): `.txt`, `.md` or
    `.markdown`; 1 byte to 10 MiB; the backend's file-name rules. Rejected files are listed with
    the reason and never sent.
  - At most two transfers run at once. Each can be cancelled.
  - A file that is already queued or in transfer is ignored if added again.
- **Transfer progress is not processing progress.** The bar shows bytes sent. A 201 shows
  "Uploaded · Queued for processing"; the document then appears in the table as Queued and moves
  to Ready or Failed as the backend reports.
- **Safe retry.** After a lost connection the server may have stored the file although no answer
  arrived. Retry therefore first lists recent documents and looks for one with the same name and
  SHA-256 created since the first attempt; if found, the upload is marked done instead of sent
  again. Without `crypto.subtle` (a non-secure context) this check is skipped and the file is
  sent again.

### Processing status (polling)

There is no push API. `polling.ts` holds the rules:

- **Active** means `pending`, or `processing` that reported progress in the last 15 minutes (the
  backend's own threshold for an abandoned attempt).
- **Cadence** while anything visible is active: every 2 s for 30 s, every 5 s up to 5 minutes,
  then every 15 s. Nothing is polled when nothing is active or the tab is hidden.
- **One poller per screen:** the list (Knowledge Base) or the summary (Overview). Each poll also
  updates the per-document cache, so an open detail panel doesn't poll the same document again; it
  polls by itself only when no list on screen contains its document.
- **When a document finishes,** the other lists refresh (for example the review count), and a
  screen-reader announcement is made.
- **Stalled or failed documents** stop being polled. "Retry processing" is offered for failed
  documents, stalled processing, and documents queued for over two minutes.

### Trust review, re-index, delete

- **Only allowed transitions are offered or sent:** approve from flagged or quarantined;
  quarantine from clean, flagged or approved. Unscreened documents have no review actions.
- **Every state change confirms first,** and the confirm button is disabled while the request
  runs.
- **Results:** success and failure are reported in a toast. After any change the workspace's
  document queries are invalidated. A 403 also refreshes the user's permissions.
- **Review needs `tenant:update`.** The tab and actions are hidden without it, the route answers
  403, and the backend refuses members and API keys (verified against the real API).
- **Re-index never changes trust,** and is offered only for documents that are Ready.
- **Delete** removes the row and closes the panel; a 404 is treated as "already deleted".

### Deliberately absent

| Missing | Why |
|---|---|
| Document preview | No content endpoint (BD-3). The panel says so and keeps a Preview section for it |
| Server-side search and sort | BD-9. Name and status filters work on loaded pages and are labelled that way |
| Exact counts for large workspaces | BD-9. Tiles show "≥ N" beyond 500 documents |
| Uploader names | The API returns ids only. The panel shows "You", "A workspace member" or "An API key" |
| Recent questions, usage, charts | BD-1 and BD-10 |
| "Invite people" quick action | The members screens arrive in G2.18 |

## Ask (G2.17; conversations and streaming since Phase 3)

**Phase 3 (ADR-0042).** Answers now go through a saved conversation: the first question creates
one (`POST /v1/conversations`), each question is `POST /v1/conversations/{id}/messages` read as
Server-Sent Events by `ApiClient.stream` (same refresh and stale-session rules as every request),
and the streamed text is shown as a draft until the final answer replaces it. The conversation
strip above the questions shows the open conversation, lists the user's saved ones (History) and
starts a new one. A reopened conversation shows its answers and citation links; passage excerpts
are not kept on the server, so the Sources panel says so. "Sources only" questions are still plain
`POST /v1/rag/query` calls and are not saved. Nothing is written to browser storage. Stop aborts
the request and the server stores the answer as cancelled. The text below describes the original
single-session design; where it says questions are not remembered, Phase 3 supersedes it.

Code: `src/features/ask/`. One endpoint answers questions, `POST /v1/rag/query`; the model list
comes from `GET /v1/llm/models`.

### What the backend supports, and what the page therefore does

| Backend fact | Consequence in the UI |
|---|---|
| Single-turn and stateless; no conversation storage (BD-1) | Each question is sent alone. Earlier questions are never sent back. The session's questions live in memory only |
| No streaming and no server-side cancel (BD-2) | The answer appears all at once. No simulated typing or phases; a single "working" line with elapsed seconds. Stop only ends the browser's wait |
| The request accepts `question`, `limit`, `mode` and `model` only; anything else is a 422 | No document, workspace or filter fields are sent. The workspace is the session's |
| The default answer model is a server setting and is not exposed | The selector's first choice is "Default", which sends no `model` field. The model actually used is shown from `answer.generation` |
| No document text or page numbers (BD-3) | Source cards show the API's 300-character excerpt, passage number and character range, and say that full text isn't available |

### Answer states

`presentation.ts` is the only place that maps the API's states and codes to what is shown.

| `answer.status` (`reason`) | Shown |
|---|---|
| `answered` | The text, with `[S1]` labels as citation chips; cited sources as evidence |
| `insufficient_evidence` | "The documents don't contain enough to answer this." No answer. The model's remark, if any, is shown as a note. Passages are "retrieved", not evidence |
| `no_evidence` (`no_relevant_documents`) | "No relevant documents found", with Upload and Rephrase |
| `not_generated` (`retrieval_only`) | "Sources only" |
| `not_generated` (`no_model_configured`) | "No answer model is configured", with the passages |
| `not_generated` (`external_inference_disabled`) | "This workspace only uses local models", with the passages |

- **There is no "refusal" state** in the backend: a model that declines is reported as
  `insufficient_evidence`.
- **Warnings stay visible:**
  - `unsupported_sentences` are listed and underlined ("a warning to check, not a verdict");
  - an answer that cites nothing is flagged;
  - `finish_reason: length` adds "may be cut off".

### Rendering and sources

- **The answer is rendered as text nodes,** never HTML: paragraphs, bulleted and numbered lists,
  and citation chips (`answerText.ts`). Markdown and HTML from the model stay inert. A label
  becomes a chip only if the response has a citation with that label.
- **Sources panel:** "Cited in the answer" is separate from "Also retrieved, not cited". For any
  state other than `answered`, every passage is listed as "Retrieved passages" and described as
  not evidence.
- **Each card** shows the filename (a link to the Knowledge Base detail panel), passage number and
  character range, excerpt, similarity score, the document's trust level, and screening notes
  (`instructions_withheld`, `superseded`) in plain words.
- **Quarantined documents never appear:** the backend excludes them from retrieval (checked
  against the real API).

### Model selector

- Needs `gateway:use`. Other roles have no selector and get the default model.
- Choices: "Default", then each route as "Fast" or "Quality" (with its alias when a tier has
  several). Provider model ids are not shown.
- A route with `available: false` is disabled. The API gives no reason, so the text is derived
  from the route: Quality needs the workspace opt-in; external routes need external inference.
- The choice lasts for the page session (memory only). It is never written to `localStorage`
  (**this corrects the G2.14 specification**, which stored the alias).
- **No fallback.** If the backend refuses the chosen model (`quality_models_not_enabled`, limits,
  timeouts), the turn shows the error. "Ask with the default model" is a separate, explicit
  action that creates a new turn.

### Errors

Every code of the RAG and gateway modules has copy and actions in `errorView`; server `detail`
text is never shown. Each error keeps the question in the composer and offers Details with the
code, status and request id. `Retry-After` disables "Try again" until it elapses. The request is
never retried automatically.

### Stop

Stop aborts the fetch (AbortController), marks the turn "Stopped", restores the question to the
composer and allows a new question at once. A response that still arrives is ignored, because the
turn is no longer pending. The copy says the server may still finish the request.

### Asking about a document

The document panel links to `/ask?about=<document id>`. The page validates the id, fetches the
document through the workspace's API (so it exists and belongs to the active workspace), shows
"Asking about <file>", pre-fills "In <file>, " and removes the parameter from the URL. **The RAG
API cannot restrict retrieval to one document,** and the banner says so. After an answer the turn
states whether it cites that document.

### Recent questions and privacy

- The session's questions are held by `AskProvider` in the app shell, so a pending answer survives
  moving between pages, and the Overview can list the five most recent with their outcome.
- Nothing is persisted: no `localStorage`, `sessionStorage`, IndexedDB, cookies or URL. Questions
  and answers are gone on reload, sign-out and workspace change (the provider is keyed by
  workspace).

### Testing notes

- The integration tests use `src/test/fakeRag.ts`, which follows the endpoint's rules (strict
  fields, permissions, model lookup, the Quality opt-in, quarantine exclusion).
- The browser tests run against the real API with the backend's offline `fake` provider. It echoes
  its prompt, which the backend classifies as `insufficient_evidence`; a real `answered` response
  needs a real model, so that state is covered by the integration tests only.

## Settings and Activity (G2.18)

Code: `src/features/settings/` and `src/features/activity/`. No backend code changed. Each row of
the matrix was checked against the backend code, not older specifications.

### Capability matrix

| Feature | Endpoint | Permission | Status | Limitation |
|---|---|---|---|---|
| Activity (audit log) | `GET /v1/audit-log` with `action`, `outcome`, `resource_type`, `from`, `to`, `limit`, `cursor` | `audit:read`, user sessions only | Built | The API returns actor ids, not names; names come from the member list when the role may read it |
| Profile | `GET /v1/me` | any signed-in user | Read-only | No endpoint changes a name or email |
| Change password | `POST /v1/me/password` | any user session | Built | 401 means "wrong current password" |
| Reset password by email | none | – | **Unavailable** | BD-5 |
| List or end sessions | none | – | **Unavailable** | BD-12; changing the password ends other sessions |
| Workspace details | `GET /v1/tenant` | `tenant:read` | Built | – |
| Rename workspace | `PATCH /v1/tenant` (`name`) | `tenant:update`, user sessions only | Built | – |
| Quality opt-in | `PATCH /v1/tenant` (`settings`) | `tenant:update`, user sessions only | Built | The PATCH replaces the whole settings object and has no version check (BD-8); see below |
| External providers setting | `GET /v1/tenant` | `tenant:read` | Read-only by choice | Shown for reference; not changeable in the app |
| Members | `GET /v1/members?status=` | `members:read` | Built | – |
| Change role, remove member | `PATCH` / `DELETE /v1/members/{id}` | `members:manage`, user sessions only | Built | Leaving a workspace yourself is not offered in the app |
| Roles | `GET /v1/roles` | `roles:read` | Built (used for role pickers) | – |
| Invitations | `POST`, `GET ?status=`, `DELETE /v1/invitations` | `members:manage`, user sessions only | Built | No email delivery (BD-7): the link is shown once for the inviter to share |
| API keys | `GET ?status=`, `POST`, `DELETE /v1/api-keys` | `apikeys:manage`, user sessions only | Built | – |
| Models | `GET /v1/llm/models` | `gateway:use` | Read-only | Routes are operator configuration; the default route and the limits are not exposed (BD-10) |

### Decisions

- **Quality opt-in without overwriting other settings.** `writeSetting` reads the settings again
  immediately before writing, changes only `quality_models_enabled`, sends the result, and the
  page then shows what the server stored. A change made by someone else in the few milliseconds
  between that read and the write could still be lost; closing that window needs BD-8. Renaming
  sends `name` only, so it can't touch settings.
- **One-time secrets never enter a cache.** Creating an API key or an invitation, and changing a
  password, are plain calls instead of TanStack mutations (a mutation keeps its variables and
  result in memory for minutes). The secret or link lives in component state while its dialog is
  open. That dialog can't be dismissed with Escape or an outside click.
- **Invitation links** are `<this origin>/invite?token=<token>`, built from the token the API
  returns once. Nexus sends no email, and the UI says so; nothing claims an email was sent.
- **Wrong current password.** The API answers 401. The client's `unauthorizedIsError` option
  treats that as a form error for this one call instead of refreshing and signing the user out.
- **Role controls mirror the backend's rules** (no control on your own row; only roles at or
  below your rank; API keys only developer, member or viewer). The backend enforces them again:
  403 for authority, 409 for the last owner.
- **Activity filters are the API's own** and live in the URL. Detail values under secret-looking
  keys are hidden as a second line of defence; the backend records none.
- **Every state change confirms first.** Forms keep their values on failure, buttons are disabled
  while a request runs, and errors show safe copy plus the request reference.

### Test coverage

- **Unit and integration** (`settings.unit.test.ts`, `settings.app.test.tsx`): 38 tests against
  `src/test/fakeManagement.ts`, which follows the backend's rules.
- **Browser, real API** (`tests/e2e/settings.spec.ts`): 10 tests, nothing mocked. Each permission
  claim is also checked with a direct API call (member, viewer, admin against owner, API key).

## Production build (G2.19)

### Code splitting

Routes load their code on demand (`src/app/pages.tsx`). The initial download is the session
runtime and the shell; each feature is a chunk fetched when its route first renders.

| Chunk | Loaded by |
|---|---|
| auth (`features/auth/routes.ts`) | `/login`, `/signup`, `/invite`, `/forgot-password` |
| overview | the Overview |
| ask | Ask |
| knowledge (`features/knowledge/routes.ts`) | Knowledge Base: documents, review, detail panel |
| activity | Activity |
| settings (`features/settings/routes.ts`) | the settings frame, Profile, Password & security, Workspace, Models |
| members, api-keys | their own chunks: only some roles can open them |
| forms (zod, react-hook-form) | only by pages with forms (sign-in, settings); not by the shell |
| command menu | first use of Ctrl+K (warmed 1.5 s after the shell appears) |

- **No blank frame between pages.** React Router runs navigation as a transition, so the page
  being left stays on screen until the next chunk has loaded.
- **Deep links** show `PageFallback` inside the shell (it reserves the page's height and stays
  invisible for a moment, so a fast load never flashes); signed-out pages show the full-page
  loader.
- **Preloading.** Hovering or focusing a sidebar link fetches its chunk.
- **A chunk that can't be downloaded** (offline, or a release replaced it) ends in "Reload to
  continue", not a blank screen (`isChunkLoadError`, `RouteErrorBoundary`).
- **The session channel no longer uses zod** (`src/auth/channel.ts` validates its seven message
  shapes by hand), which is what took the forms library out of the initial download.

### Bundle size

`npm run size` (also part of the web image build) measures gzip sizes from `dist/` and fails on:
initial JavaScript over 200 kB, an on-demand chunk over 45 kB, a cycle between chunks, a `data:`
URI in a stylesheet, a source map, a local host name, or `__nexusDev`.

| | Before G2.19 | After |
|---|---|---|
| Initial JavaScript (gzip) | 234.2 kB (everything) | **168.3 kB** in 8 files |
| On-demand JavaScript (gzip) | none | 82.2 kB in 13 chunks; largest 37.2 kB (forms) |
| All JavaScript (gzip) | 234.2 kB in 5 files | 250.5 kB in 21 files |
| Initial CSS (gzip) | 13.7 kB | 6.9 kB |

- The total grew by 16 kB: separate files compress less well than one. The cost a visitor
  pays up front fell by 66 kB (28 %).
- Measured by `npm run size` on the final G2.19 build.
- What is left in the initial download is mostly libraries: React, React DOM and the router
  (78 kB), Radix UI (32 kB), TanStack Query and icons (28 kB). App code is about 31 kB.
  Going lower means replacing a library, which G2.19 did not do.
- `experimentalMinChunkSize` merges very small shared chunks into a neighbour, so some chunk
  file names don't describe everything inside them.

### Defects the production build had (found and fixed in G2.19)

The app had only ever run on the Vite dev server. Opening the built app in a browser found:

1. **A blank page at startup.** The vendor chunk rule matched `@floating-ui/react-dom` as
   "react", so the `react` and `ui` chunks imported each other and React was undefined when
   first used. The rule now matches the package directory exactly (`vite.config.ts`).
2. **Fonts blocked by the CSP.** Small font files were inlined as `data:` URIs. Inlining is off
   (`assetsInlineLimit: 0`).
3. **Two CSP violations**: zod's `eval` probe (fixed with `jitless`, `src/lib/zod.ts`) and the
   dialog scroll lock's inline `<style>` (fixed with a per-response nonce, `src/lib/cspNonce.ts`).
   See [security-headers.md](security-headers.md).

4. **A false "Some Nexus services are unavailable" banner.** The app polls `/readyz`
   (`Banners.tsx`); the first version of the web server didn't proxy it. See
   [ADR-0037](adr/0037-production-web-server.md).

5. **Two quick reloads could end the session.** Not specific to the production build, but
   first seen there. See [Pages left during a renewal](#pages-left-during-a-renewal-g219).

`npm run size` and `production.spec.ts` now fail on each of the first four; the fifth has its
own unit and browser tests.

### Constraints for future frontend work

- Import `z` from `@/lib/zod`, never from `zod` (lint enforces it).
- Don't add inline `<script>` or `<style>` to `index.html`, and don't load anything from
  another origin: the CSP allows this origin only.
- A library that injects `<style>` elements must support a nonce (`get-nonce`, or its own
  option) and be given `readCspNonce()`.
- A new route goes through `src/app/pages.tsx`.
- Marketing motion goes through `Reveal.tsx` and `marketing.css`; don't add an animation
  library for it, and keep the "visible by default" rule.
- A new same-origin path outside `/v1/` must be added to the web server
  (`deploy/web/templates/locations.inc.template`) as well as to the dev proxy
  (`vite.config.ts`); otherwise production answers it with the app's HTML.

## Landing page and motion (G2.20)

Code: `src/features/marketing/` (`LandingPage.tsx`, `ProductPreview.tsx`, `FeatureVisuals.tsx`,
`Reveal.tsx`, `marketing.css`). No dependency was added.

### Routes and sessions

| Route | Signed out | Signed in |
|---|---|---|
| `/` | The landing page | Redirect to the workspace, as before (`HomeRoute` in `guards.tsx`) |
| `/home` | The landing page | The landing page, offering "Open workspace" instead of sign-in and sign-up |
| `/login`, `/signup`, `/w/...` | Unchanged | Unchanged |

- Before G2.20, `/` sent signed-out visitors to `/login`. Nothing else about routing or
  authentication changed, and there is no second authentication path: "Get started" is a link to
  `/signup`, "Sign in" a link to `/login`.
- The page calls no API. A visitor without a session cookie causes no request to `/v1` at all
  (asserted in the browser test). It only reads the session state the app already has.
- It is also shown where the app itself can't start (an unsupported browser, a blocked second
  tab, the API unreachable): it needs none of that.
- The web server needed no change: `/` and `/home` are ordinary application routes.

### Content rules

- Every statement describes something the product does today. The section list, the six
  features and the six security points map to G2.16–G2.19 behaviour.
- The product preview and the feature visuals are authored compositions in the app's own tokens
  and type scale, with invented data (the "Larkspur Logistics" workspace). The preview is
  labelled "Sample data" and captioned as an illustration. It is `aria-hidden`, has nothing
  focusable, and screen readers get one written description instead.
- Absent on purpose: customer names, testimonials, numbers, certifications, contact details,
  social links, legal links (no such pages exist), analytics and any third-party script.
- A unit test fails if the page mentions a certification or an absolute security claim.

### Motion system

All motion is CSS (`marketing.css`). JavaScript only flips two data attributes
(`Reveal.tsx`, about 60 lines, using `IntersectionObserver`).

| Motion | How | Timing |
|---|---|---|
| Hero entrance and scroll reveal | `Reveal` sets `data-reveal="pending"` before first paint, then `"shown"` when the element enters the viewport; CSS transitions opacity and a 14 px lift | 620 ms, siblings staggered 70 ms; once per element |
| Product preview sequence | `usePlayOnView` sets `data-play="true"` when 30 % of the preview is visible; CSS keyframes with delays do the rest | Question typed 0.4–1.8 s, answer 2.0 s, citations 2.9 s, sources 3.4 s, cited passages highlighted 4.3 s; then it rests. "Replay" runs it again |
| Micro-interactions | CSS transitions on links (underline grows), calls to action (1 px lift, arrow nudge, press), cards (border and 2 px lift), the mobile menu (fade and slide) | 150–200 ms |
| Header | Gains its background and border after 8 px of scroll | 200 ms |

Rules the implementation follows:

- **Visible by default.** A hidden starting state exists only while a script has marked the
  element. Without the script, without the stylesheet, or without `IntersectionObserver`, the
  whole page is visible. Keyframes describe the start only; the end state is the normal style.
- **Nothing loops.** After the preview sequence no animation is running (asserted with
  `document.getAnimations()`).
- **Only opacity, transform, clip-path and colours** are animated; revealing causes no layout
  shift (asserted).
- **No scroll hijacking**, no animation that blocks the keyboard, no page-transition effect
  (navigation is not delayed).
- **Reduced motion** (`prefers-reduced-motion: reduce`): `Reveal` marks nothing, the preview
  shows its final state at once, the Replay button is hidden, hover lifts are off, and anchor
  links jump instead of scrolling smoothly.
- The preview is an illustration of the interface. The answer appears as a whole; nothing
  imitates a model generating text, and no request is made.
- **Page transitions** between routes were not added: React Router already keeps the old page
  on screen until the next chunk is ready, and an extra effect would only delay navigation.

A section that is jumped over (for example by a navigation link) reveals when it is first
scrolled to, not before.

### Performance and metadata

- The landing page is its own chunk: 7.9 kB of JavaScript and a small stylesheet (gzip), loaded
  only on `/` and `/home`. Authenticated routes never load it, and the landing page loads no
  feature chunk and not the forms library (both asserted in the browser test).
- A visitor to the landing page downloads the shared initial bundle plus that chunk: about
  177 kB of JavaScript gzipped. The shared bundle is React, the router, the UI primitives and
  the session runtime; a lighter landing page would need a separate entry point, which G2.20
  did not build.
- There are no images in the page: every visual is markup, so it stays sharp and adds nothing
  to lazy-load. The one image is `public/og-image.png` (163 kB), a screenshot of the real page
  used only for link previews.
- `index.html` carries the title, description, Open Graph tags and `theme-color`.
  `og:image` is a relative path (`/og-image.png`) because the public origin isn't known at build
  time; some link-preview services require an absolute URL.
- `public/robots.txt` allows the public page and disallows `/w/`, `/v1/` and the invitation and
  session pages.
- The page title is set while the landing page is mounted and restored when leaving it.

### Tests

- Unit (`marketing.test.tsx`, 16): content and heading structure, destinations, session-aware
  routing, the mobile menu, the preview's description, no unverifiable claims, reveal and
  preview helpers with a controllable observer, reduced motion, missing observer.
- Browser (`tests/e2e/marketing.spec.ts`, 12): public and API-free, navigation and calls to
  action, keyboard order, mobile menu focus trap, four viewport sizes without horizontal
  overflow, reveal, the preview sequence and Replay, reduced motion, accessibility in both
  themes on desktop and phone, signed-in behaviour and reloads, chunk separation, and the
  production Content-Security-Policy with no violation.

## Visual design (G3)

The design system is specified in
[product/design-redesign-audit.md](product/design-redesign-audit.md), section 4, and lives in
`src/styles/tokens.css`, `tailwind.config.ts` and `src/styles/index.css`.

- **Rules, not boxes.** Group content with a hairline (`border-border`) and space. A filled,
  bordered container is for floating layers and inputs only.
- **`.label`** is the mono index label (section labels, table headers, metadata).
- **`.surface-invert`** flips a subtree to the opposite palette (landing sections, the sign-in
  brand panel). Inside it, keep using the normal token classes.
- **Orange means evidence, location, the primary action or focus.** Don't use it for decoration.
- **Type:** `text-display-xl/lg/md` for landing statements, `text-title` for page titles,
  `text-answer` (17 px) for answers, `text-lead` for intros. Inter is loaded with its
  optical-size axis (`@fontsource-variable/inter/opsz.css`).
- **The landing specimen never types or streams.** Its sequence only brings in citation marks
  and sources.
- `tests/e2e/gallery.spec.ts` (run with `NEXUS_E2E_GALLERY=<folder>`) captures every screen for
  review; it is skipped otherwise.
- `contrast.test.ts` checks every token pair, including text placed directly on the page.

## API integration notes

- **One client:** `src/api/client.ts`. Same-origin relative paths only (absolute URLs throw);
  `credentials: "same-origin"`; never `X-API-Key`; AbortController support.
- **Errors** become `ApiError` (`src/api/errors.ts`) with:
  - `kind`: `http`, `network`, `aborted`, `stale` or `session-ended`;
  - `status`, `code`, `requestId` (from `X-Request-ID`), `retryAfter` and `fieldErrors`.
- **User copy** comes from one map keyed by `code`, then by status. Server `detail` is never shown,
  except the identity service's 422 policy messages on auth forms.
- **Validation errors (422)** arrive as problem+json `{detail: "Request validation failed",
  errors: [{loc, msg, type}]}` (`nexus/api/errors.py`).
  - The OpenAPI document still advertises FastAPI's default `{detail: [...]}`, so the parser
    accepts both.
  - This corrects [api-contract.md](product/api-contract.md).
- **Retries:** queries retry only network errors and 502, 503 and 504 (at most twice, honouring
  `Retry-After`). Mutations never retry.

## Browser compatibility

| Area | Support |
|---|---|
| Tested | Microsoft Edge 158, Chromium 159 and Firefox 159, via Playwright on this workstation: the dev server and the production build behind nginx over TLS. Chromium and Firefox since Milestone 6 ([report](reports/milestone-6/README.md) section 2): every suite passes in all three. Desktop browsers only; phone and tablet are viewport sizes |
| Not tested | Safari/WebKit, real phones and tablets, touch input, screen readers. Upload progress on a slow connection is tested in Chromium browsers only (it needs the Chrome DevTools Protocol) |
| Expected to work | Current Safari. Web Locks and BroadcastChannel are available from Safari 15.4 and Firefox 96 |
| `navigator.locks` | Available only in secure contexts: HTTPS or `localhost`/`127.0.0.1`. Plain HTTP from a LAN address runs in single-tab mode |
| JavaScript target | ES2022. Old browsers without it are unsupported |
| Laptop | **Not validated on the 8 GB laptop.** Everything was run on the workstation |

## Activity: model usage (Phase 9)
Owners and admins (`billing:read`) see model usage for the last 30 days above the audit log
(`features/activity/UsagePanel.tsx`, `GET /v1/llm/usage?days=30`): calls and failures, tokens, the
known cost with the number of calls without a price, and a per-model table including calls made by
background tasks (agent runs, evaluations, the judge). The totals are computed by `usageTotals`
(unit-tested); nothing is estimated.
