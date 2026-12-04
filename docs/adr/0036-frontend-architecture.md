# ADR-0036: Frontend architecture: a static React SPA behind a same-origin proxy (task G2.14)

- **Status:** Accepted (task G2.14). The specification only; implementation starts in G2.15.
- **Date:** 2026-11-26
- **Supersedes:** the frontend technology choice in `docs/IMPLEMENTATION_PLAN.md` §6.6 (a Next.js
  App Router console with a backend-for-frontend route handler). The plan's other frontend
  principles stay:
  - a client of the public API only;
  - shadcn/ui and Tailwind;
  - types generated from OpenAPI;
  - Vitest and Playwright;
  - no tokens in `localStorage`.

## Context
- **No CORS, and a strict refresh cookie.** The backend (M1, ADR-0012) issues the refresh token as
  an `HttpOnly; Secure; SameSite=Strict` cookie on `/v1/auth`, returns the access token in the
  JSON body (to be kept in memory), and uses a double-submit CSRF cookie. It has no CORS
  configuration.
- **Refresh reuse revokes the session,** so concurrent refreshes from two tabs must never happen.
- **The console is authenticated end to end:** no public, SEO-relevant pages.
- **Deployment targets include an 8 GB laptop** (G2.8–G2.13 memory work): every resident process
  counts.
- **Nothing has been built:** `frontend/` contains only `.gitkeep`.

## Decision
1. **A React 18 + TypeScript single-page application built with Vite** into static files. It uses
   React Router, TanStack Query, Tailwind and shadcn/ui (Radix), react-hook-form + zod, and
   openapi-typescript (development only).
2. **Same origin through a reverse proxy.**
   - Production: a small static web server (`web` service, chosen and pinned in G2.19) serves the
     SPA and proxies `/v1`, `/healthz`, `/readyz` and `/.well-known` to the API.
   - Development: Vite's proxy does the same.
   - No CORS is added to the API.
3. **No backend-for-frontend.** The API already keeps the refresh token in an HttpOnly cookie. A
   BFF would add a second auth surface and a Node runtime without improving token safety.
4. **Tokens in memory, refresh single-flight across tabs** (Web Locks plus BroadcastChannel). The
   workspace-scoped query cache is cleared on workspace switch and logout.

## Amendment (G2.19)
- The app is served by nginx as decided here; details and the edge security policy are in
  [ADR-0037](0037-production-web-server.md).
- Renewing on every page load, combined with rotation that has no grace period, made a page
  left mid-renewal lose the session. The client now sends renewals with `keepalive` and waits
  for an orphaned one; `localStorage` holds a bare timestamp for that, the one exception to
  "preferences only". See docs/frontend.md, "Pages left during a renewal".

## Consequences
- One fewer server process; the SPA is cacheable static files; the security headers (a strict CSP)
  are set by the proxy.
- No server-side rendering. That's acceptable, because every page needs a session anyway.
- The proxy becomes a deployment component (G2.19) and must be pinned and security-reviewed like
  the other images.
- Streaming (after BD-2) uses `fetch` with a `ReadableStream` (SSE format) through the same proxy.
  The proxy must not buffer `text/event-stream`.

## Amendments (G2.15, implementation)

The decision stands. Implementing it changed these details; each is recorded where it applies.

1. **No tokens over BroadcastChannel.**
   - Decision 4 originally implied sharing the refreshed access token between tabs. Instead,
     each tab refreshes for itself inside the exclusive lock, and the channel carries only event
     names and a workspace id.
   - Cost: one refresh per open tab per token lifetime.
   - Protocol and failure behaviour: [docs/frontend.md](../frontend.md#cross-tab-refresh-coordination).
2. **React Router 7 (library mode)** instead of 6: v6 is affected by an open-redirect advisory
   fixed only in 7.18. The data-router API is the same.
3. **Vite 6 and Vitest 4** (current majors supported by the installed Node 20.10) and **zod 4**,
   to clear the advisories `npm audit` reported on older lines. `npm audit` reports 0
   vulnerabilities.
4. **The 422 validation shape is `errors[]`** inside problem+json (the OpenAPI document still
   advertises `detail[]`); the client accepts both.
5. **The tests use an in-memory identity fake instead of MSW,** and Playwright drives the installed
   Edge (no browser download).
