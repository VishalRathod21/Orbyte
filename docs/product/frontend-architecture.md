# Frontend architecture (G2.14)

Decision record: [ADR-0036](../adr/0036-frontend-architecture.md). Contract:
[api-contract.md](api-contract.md).

## Constraints from the real backend

1. **Same origin is mandatory.** The API has no CORS, and the refresh cookie is
   `HttpOnly; Secure; SameSite=Strict` on `/v1/auth`. So the SPA and `/v1` must share an origin
   through a reverse proxy.
2. **The access token lives in memory only;** the refresh token is HttpOnly and set by the API
   itself. So no backend-for-frontend is needed to protect tokens.
3. **Refresh rotation with reuse detection:** two concurrent refreshes revoke the session. So
   refresh must be **single-flight across tabs**.
4. **One session is one workspace,** and switching revokes the old session. So the cache is scoped
   by workspace and cleared on switch, and tabs follow each other.
5. **No streaming or push.** So answers are request and response, and status uses polling. Design
   the streaming seam now, implement it after BD-2.
6. **Deployment targets include an 8 GB laptop** (G2.8–G2.13). So the frontend should add no
   runtime server process.

## Selected stack

| Concern | Choice | Why (and what was rejected) |
|---|---|---|
| Language | **TypeScript** (strict) | Types generated from the backend's OpenAPI |
| UI library | **React 18** | Team-standard, mature ecosystem, matches shadcn/ui and Radix |
| Build | **Vite** (static SPA) | **Next.js rejected for this product** (it supersedes plan §6.6): every screen is behind login, so SSR or SEO gains nothing; a BFF is unnecessary (constraint 2); a Node server adds a process and memory (constraint 6) and a second auth surface. Vite builds static files any web server can serve. |
| Routing | **React Router 7, library mode** (data router: `createBrowserRouter`); guards are route elements | Simple, file-free routes; nested layouts for the shell and settings. **G2.15 correction:** v6 is affected by an open-redirect advisory (GHSA-wrjc-x8rr-h8h6) fixed only in 7.18, and v7's library mode keeps the same API |
| Server state | **TanStack Query 5** | Caching, polling (`refetchInterval`), retries off for mutations, invalidation, and cache clearing on workspace switch |
| Client state | **React context plus a tiny token store** (`useSyncExternalStore`). **No Zustand.** | Only the session, theme and the in-memory Ask history are client state; a store library isn't justified yet |
| Styling | **Tailwind CSS** with design tokens as CSS variables | Tokens in [design-system.md](design-system.md); no CSS-in-JS runtime |
| Components | **shadcn/ui** (copied source, built on **Radix UI** primitives) | Accessible primitives we own and re-skin; no component-library lock-in |
| Forms | **react-hook-form + zod** | Schemas mirror backend limits (lengths, slug regex); server 422s are mapped back to fields |
| API types | **openapi-typescript** (development only) generating `src/api/schema.d.ts` from the backend's `openapi.json` | Types without a runtime code generator; CI fails when the snapshot drifts |
| Command menu | **cmdk** (used by the shadcn Command component) | Cmd/Ctrl+K |
| Icons | **lucide-react** | Consistent 16 px line icons |
| Testing | **Vitest + Testing Library + axe-core**; **Playwright** end-to-end | Unit and integration tests against an in-memory fake of the identity API that models refresh rotation and reuse detection (G2.15: this replaced MSW, which would have needed the same stateful model); end-to-end against the real API |
| Lint and format | ESLint (typescript-eslint, jsx-a11y, react-hooks) + Prettier | Accessibility linting from the start |

Deliberately **not** added: Redux or Zustand, an Axios-like client (fetch is enough), a date
library beyond `Intl`, chart libraries (no metrics API yet), Markdown rendering (answers are plain
text, see Security), or i18n frameworks (English-only MVP, with strings kept in place for later
extraction).

## Folder structure (`frontend/`)

```text
frontend/
  index.html
  vite.config.ts            # dev proxy: /v1, /healthz, /readyz → http://127.0.0.1:8080
  src/
    main.tsx                # providers: QueryClient, Session, Theme, Router
    app/
      router.tsx            # route tree, guards (requireSession, requirePermission)
      shell/                # Sidebar, Header, WorkspaceSwitcher, UserMenu, CommandMenu
      errors/               # RouteErrorBoundary, NotFound, Forbidden, SessionExpired
    api/
      schema.d.ts           # generated from backend OpenAPI (committed)
      client.ts             # fetch wrapper: auth header, problem+json → ApiError, 401 → refresh once
      upload.ts             # XHR upload with progress
      errors.ts             # ApiError, code → message map
      keys.ts               # query-key factory, scoped by tenant id
    auth/
      tokenStore.ts         # in-memory access token and CSRF; subscribe; expiry timer
      refresh.ts            # single-flight refresh (Web Locks + BroadcastChannel)
      SessionProvider.tsx   # bootstrap: refresh, then /v1/me; exposes user, tenant, permissions
      permissions.ts        # can(permission), <Can permission="…">
    features/
      auth/                 # Login, Signup, Invite, ForgotPassword pages
      overview/
      ask/                  # AskPage, Composer, Turn, CitationChip, SourcesPanel, useAsk
      knowledge/            # DocumentTable, UploadDialog, DocumentPanel, ReviewQueue, polling hooks
      activity/
      settings/             # profile, workspace, members, invitations, api-keys, models
    components/ui/          # shadcn components (button, dialog, table, badge, …), re-skinned
    components/             # StatusDot, TrustBadge, EmptyState, ErrorState, Skeletons, CopyButton
    lib/                    # format (bytes, relative time), validation (filename rules), a11y helpers
    styles/tokens.css       # CSS variables: dark and light
  tests/e2e/                # Playwright specs
```

The rule is **feature folders own their screens, hooks and queries**. Only components used by two
or more features go in `components/`. There are no layered abstractions over TanStack Query: each
feature exposes small `useXxx` hooks.

## Routing strategy

- **Public routes:** `/login`, `/signup`, `/invite`, `/forgot-password`, `/session-expired`.
- **App routes:** under `/w/:slug` (see [information-architecture.md](information-architecture.md)).
- **Guards,** as route loaders:
  - `requireSession`: bootstraps the session or redirects to `/login?next=`.
  - `requireWorkspace(slug)`: the slug must equal `session.tenant.slug`, otherwise offer a switch or
    404.
  - `requirePermission(p)`: renders `/403` inside the shell.
- **Lazy loading:** each feature is a `lazy()` route chunk. Auth pages, shell and Overview are in
  the main chunk.

## API client

```ts
// shape only (no implementation in G2.14)
type ApiError = { status: number; code?: string; title: string; detail: string;
                  requestId?: string; retryAfter?: number; fieldErrors?: Record<string, string> };
api.get<T>(path, { query, signal }) / api.post<T>(path, body, { signal }) / api.patch / api.delete
uploadDocument(file, { onProgress, signal }) // XHR: POST /v1/documents?filename=…
```

- **Every call:** `credentials: "same-origin"`, plus `Authorization: Bearer` from `tokenStore`.
  An `X-API-Key` header is never sent.
- **Responses:**
  - `application/problem+json` parses to `ApiError`. The `X-Request-ID` header becomes
    `requestId`, and `Retry-After` becomes `retryAfter`.
  - 422 `errors[]` (problem+json, see [api-contract.md](api-contract.md)) becomes `fieldErrors`;
    FastAPI's default `detail[]` is also accepted.
- **401 on a non-auth endpoint:** await `refresh()` (single-flight), then retry the request once.
  A second 401 or a refresh failure ends the session.
- **Retries:**
  - Queries retry only network errors and 502/503/504, at most twice with backoff, honouring
    `Retry-After`.
  - **Mutations and `POST /v1/rag/query` never auto-retry:** answers cost model time, and the
    quality quota counts requests.
- **Types:** request and response types come from `schema.d.ts`. A `scripts/openapi:pull` script
  regenerates them from a running backend's `/openapi.json`. That endpoint is disabled in
  production, so CI generates the file from `create_app().openapi()`.

## Authentication and session

- **Storage:**
  - Access token and CSRF token: **memory only** (`tokenStore`).
  - Refresh token: HttpOnly cookie, never accessible to JavaScript.
  - Nothing auth-related in `localStorage`, `sessionStorage` or IndexedDB.
- **Bootstrap** (page load):
  1. Read the CSRF cookie (`__Host-nexus_csrf`, or `nexus_csrf` in development).
  2. If present, `POST /v1/auth/refresh` with `X-CSRF-Token`.
  3. Then `GET /v1/me`.
  4. With no cookie, or a 401, go to the login page.
- **Proactive refresh:** 60 s before `expires_in`, and on tab focus if within 2 minutes of expiry.
- **Single-flight across tabs** (as implemented in G2.15; the protocol and failure behaviour are in
  [docs/frontend.md](../frontend.md#cross-tab-refresh-coordination)):
  - `navigator.locks.request("nexus-session", …)` serializes every request that presents or
    replaces the refresh cookie: refresh, login, signup, invitation accept, switch and logout.
  - **Each tab refreshes for itself, one at a time.** Inside the lock it reads the current CSRF
    cookie and presents the cookie the previous holder left behind, so a rotated token is never
    reused.
  - **No tokens are broadcast.** `BroadcastChannel("nexus-session")` carries only event names
    (`refreshed`, `session-changed`, `logged-out`, `ended`) and, for workspace changes, the
    workspace id.
    - **G2.15 correction:** this draft proposed broadcasting `{access_token, csrf_token}`; that was
      dropped so that no secret ever crosses the channel.
    - The cost is one refresh per open tab per token lifetime.
  - Where the Web Locks API is unavailable (old browsers, or plain HTTP from a non-localhost
    address), a single-tab mode lets one tab run and shows "Nexus is open in another tab" in the
    others, with a takeover button.
  - This prevents refresh-token **reuse detection** from revoking the session.
- **Logout:** `POST /v1/auth/logout`, broadcast `{type: "logged-out"}`, clear tokens and
  `queryClient.clear()`, then go to `/login`.
- **Switch workspace:** `POST /v1/auth/switch-tenant`, then new tokens, broadcast
  `{type: "session-changed", tenantId}`, `queryClient.clear()`, and navigate. Other tabs refresh
  for themselves (getting the new session) and navigate to the new slug.
- **Password change:** other sessions are revoked by the server; this tab continues.

## State strategy

| State | Where |
|---|---|
| Server data (documents, members, models, tenant, audit) | TanStack Query; keys start with `["t", tenantId, …]`, so one workspace's data can never render in another |
| Session (user, tenant, permissions, tenants) | `SessionProvider` context, from `/v1/me` |
| Tokens | `tokenStore` (module memory) |
| Ask history (this session) | `AskSessionContext`, in memory, per workspace, cleared on switch or logout (BD-1) |
| UI preferences (theme, sidebar collapsed, last model alias) | `localStorage`: preferences only, no content, no ids of documents |
| Filters and pagination | URL query string (shareable, back-button friendly) |

## Polling (instead of push)

- **Documents:** `refetchInterval` returns 2000 while any visible document is `pending` or
  `processing` and less than 30 s has elapsed, then 5000, and `false` when none are. It pauses when
  the tab is hidden (`refetchIntervalInBackground: false`).
- **Index status after re-index:** every 3 s for at most 2 minutes.
- **`/readyz`:** every 60 s, for the degraded banner only.

## Streaming architecture (seam now, implementation after BD-2)

- `useAsk()` exposes a state machine: `idle → searching → generating → done | stopped | error`.
  It has `submit(question, options)` and `stop()`.
- **MVP:** `searching` and `generating` are timed phases of one `POST /v1/rag/query`; `stop()`
  aborts the fetch.
- **After BD-2:** the same hook consumes SSE over `fetch()` and a `ReadableStream` reader. It
  doesn't use `EventSource`, because that can't send the `Authorization` header. Events: `sources`,
  then `token`*, then `done | error`. `stop()` aborts the stream, and the server cancels the
  provider call.
- Components (`Turn`, `SourcesPanel`) render from the state and don't care which transport filled
  it.

## Error handling

- **Route errors:** `RouteErrorBoundary` per layout renders `ErrorState` with the request id.
- **Query errors:** rendered per region (the region keeps its layout), with "Try again" calling
  `refetch`.
- **Mutation errors:**
  - field errors go to the form;
  - conflicts (409) refetch and explain;
  - 403 shows a permission message and refreshes `/v1/me` (the role may have changed);
  - 429 shows a countdown from `Retry-After`.
- **Global:** an offline banner (`navigator.onLine` plus failed fetches) and the degraded banner
  from `/readyz`.
- **Copy:** all messages come from one map, `api/errors.ts`, keyed by `code`, then by status.
  Identity errors have no `code`.

## Forms and validation

- zod schemas encode backend limits:
  - email ≤320;
  - password 1–1024, plus the policy hint;
  - names 1–200;
  - slug regex;
  - question 1–2000;
  - filename rules;
  - API key name 1–100.
- The server stays authoritative: 422 `detail[].loc` maps onto fields.
- Submit buttons show a pending state, and double submits are blocked.

## Component architecture

- **Presentational components** take data, emit events, and don't fetch: `components/`,
  `components/ui/`.
- **Feature containers** call hooks (`useDocuments`, `useReviewTrust`, `useAsk`) and handle states.
- **Primitives come from shadcn/Radix,** never hand-rolled: dialogs, menus, tooltips, tabs, toast,
  command.
- **Permission rendering:** `<Can permission="tenant:update">…</Can>` and `can()`. Gated controls
  are **removed** when they can never apply, and disabled with a reason when a state blocks them.

## Testing strategy

| Level | Tool | What |
|---|---|---|
| Unit | Vitest | `api/client` (problem+json parsing, 401 then refresh then retry, no retry on POST), `refresh` single-flight (simulated two tabs), filename validation, error-code mapping, polling interval function, citation-label parsing |
| Component | Vitest + Testing Library + MSW | Every screen's loading, empty, error, permission and success states; keyboard paths (dialogs, menus, Review shortcuts); axe accessibility checks per screen |
| Contract | CI | Regenerate `schema.d.ts` from the backend and fail on diff; `tsc --noEmit` |
| End-to-end | Playwright against the Compose stack (fake embedder and fake model) | Journeys 1–10 from [user-journeys.md](user-journeys.md); permission matrix (viewer can't upload, member can't review); two-tab refresh without revocation; workspace switch clears data |
| Visual (optional) | Playwright screenshots | Shell, Ask, Knowledge Base, in both themes |

## Build and deployment

- **Development:** `npm run dev` (Vite on `127.0.0.1:5173`), proxying `/v1`, `/healthz` and
  `/readyz` to the host-run API on 8080.
  - It is same-origin through the proxy, so cookies work.
  - Development sets `NEXUS_AUTH_COOKIE_SECURE=false` (already enforced to be true in staging and
    production), so cookies are named `nexus_*`.
- **Build:** `npm run build` produces `dist/` (static, hashed assets).
- **Serving** (G2.19, implemented: [deployment.md](../deployment.md),
  [security-headers.md](../security-headers.md)): a `web` Compose service, the official nginx
  image pinned by digest and run as a non-root user. What was built differs from the sketch below in three ways: the API's
  `/healthz` is not proxied publicly (`/readyz` is, with a 5-second shared answer), `img-src` is `'self'` only, and the HTML document's
  `style-src` carries a per-response nonce.
  - Serves `dist/` with SPA fallback to `index.html`.
  - Reverse-proxies `/v1`, `/healthz`, `/readyz` and `/.well-known` to `api:8000` on the same
    origin.
  - Sets security headers: `Content-Security-Policy: default-src 'self'; img-src 'self' data:;
    style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none';
    base-uri 'self'; form-action 'self'`, plus `Referrer-Policy: same-origin`,
    `X-Content-Type-Options: nosniff` and `Permissions-Policy` (camera, microphone, geolocation
    off).
  - TLS terminates at the proxy in production.
- **Memory:** a static server uses tens of MB, against several hundred for a Node SSR server, so
  this fits the laptop budget.
- **CI:** lint, `tsc`, unit and component tests, contract diff and build. Playwright runs on main
  against Compose.

## Security rules (frontend)

- **Tokens:** never in storage, never in URLs, never logged. Invitation tokens are removed from the
  URL after use. API key secrets and invitation tokens are shown once and never cached by TanStack
  Query (`gcTime: 0`, not persisted).
- **Rendering:**
  - **Answers, excerpts, filenames and audit details are rendered as text.** There is no
    `dangerouslySetInnerHTML` and no Markdown-to-HTML in the MVP.
  - Citation chips are created by parsing `[S\d+]` tokens in plain text. Document content is
    untrusted, and so is anything the model writes about it.
- **Permission rendering is never authorization.** Every mutation handles 401, 403 and 404, and
  the backend decides.
- **Workspace isolation:**
  - query keys carry the tenant id;
  - the cache is cleared on switch or logout;
  - the URL slug must match the session;
  - in-memory Ask history is per workspace.
- **Upload:**
  - client-side type, size and name checks, mirroring the backend, which is still authoritative;
  - file contents are never read into memory except for sending;
  - one file per request.
- **Sensitive data:** no analytics or telemetry in the MVP (consistent with the backend's
  no-telemetry stance); error reports contain codes and request ids, never content.
- **Streaming cancellation:** "Stop" aborts the client request. The UI doesn't claim the server
  stopped until BD-2 provides it.
- **Dependencies:** pinned versions, a lockfile committed, `npm audit` in CI, and no runtime CDN
  scripts or fonts.
