# ADR-0037: Production web server, edge security and the production Compose file

- **Status:** Accepted (G2.19)
- **Date:** 2026-11-27

## Context
ADR-0036 decided that a small static web server serves the built app and proxies the API on the
same origin, and left the choice of server to G2.19. Until G2.19 the app had only ever run on the
Vite dev server. The backend's own production rules also had to be met by a real deployment:
`NEXUS_ENV=production` refuses insecure cookies, non-https origins, the fake embedder and model,
and a Qdrant URL that isn't `https://`.

## Decision

1. **Server: nginx, run unprivileged, pinned by digest.**
   The official `nginx:1.30.8-alpine-slim` (stable branch) is the runtime of a new
   `nexus-web` image (`deploy/docker/web.Dockerfile`), which makes it unprivileged itself: its
   own `nginx.conf` (pid and temporary files in `/tmp`, ports 8080 and 8443) and `USER 101`.
   The ready-made `nginxinc/nginx-unprivileged` image was the first choice and was dropped
   during G2.19: its newest stable build was five weeks old and a Trivy scan found four critical
   and two high nginx vulnerabilities in it (HTTP/2 and the resolver among them, both used
   here) that the official image had already fixed. The final image scans clean (no high or
   critical finding with a fix available, Trivy 0.56.1, 2026-11-27). A pinned `node:22-alpine` stage builds the
   app; only `dist/` reaches the runtime image. The container runs as uid 101 with a read-only
   root filesystem, no capabilities and `no-new-privileges`.
2. **One startup script owns the configuration.** `deploy/web/entrypoint.sh` validates every
   setting, renders the nginx site into `/tmp`, runs `nginx -t` and starts nginx. A missing or
   malformed setting stops the container with a message naming the variable. The image's stock
   entrypoint hooks are removed, so nothing is rendered behind the script's back.
3. **TLS has three explicit modes** (`NEXUS_WEB_TLS_MODE`, no default):
   - `terminate`: nginx holds the certificate (TLS 1.2 and 1.3), redirects plain HTTP with 308,
     and is the edge: it trusts no forwarded address.
   - `proxy`: a TLS proxy the operator names (`NEXUS_WEB_TRUSTED_PROXIES`) is in front; only its
     `X-Forwarded-For` is believed.
   - `off`: plain HTTP for local evaluation. HSTS can't be enabled in this mode.
4. **Same origin, minimal surface.** nginx proxies `/v1/`, `/.well-known/` and `/readyz`.
   `/readyz` is there because the app's status banner depends on it; its answer is shared for
   5 seconds so public traffic can't multiply dependency checks. The API's `/healthz` is not
   exposed. Requests for any other `Host` are refused (421, or a
   rejected TLS handshake). The API's contract passes through unchanged; nginx replaces only the
   errors it generates itself (502, 504, 413), in the API's problem+json format.
5. **The API learns the client address from `web` only.** `web` has a fixed address on a
   two-member network; the API's `FORWARDED_ALLOW_IPS` names exactly that address. `web`
   overwrites `X-Forwarded-For` and `X-Forwarded-Proto`, so a client can't supply its own.
6. **Security headers are set at the edge**, with a Content-Security-Policy that has no
   `unsafe-inline`, no `unsafe-eval` and no other origin. The HTML document alone gets a
   per-response style nonce (see [security-headers.md](../security-headers.md)).
7. **A separate, self-contained production Compose file**
   (`deploy/compose/docker-compose.prod.yml`). It repeats the development file's service
   definitions instead of overriding them, because the installed Compose can't remove a
   published port in an override, and because production should not inherit development ports
   by accident. `scripts/check_compose_parity.py` fails when the two files drift. Only `web`
   publishes a port, and its bind address has no default.
8. **Qdrant serves TLS inside the stack** with a certificate from an operator-supplied CA; the
   api and workers trust that CA through `SSL_CERT_FILE`. This is what lets the stack run with
   `NEXUS_ENV=production` unmodified.

## Consequences
- The production build is now exercised in a browser. Doing so found three defects that the dev
  server hides: a chunk cycle that crashed the build at startup, fonts inlined as `data:` URIs,
  and two CSP violations (zod's `eval` probe, the dialog scroll lock's inline `<style>`). All
  three are fixed, and `npm run size` now fails the build on a chunk cycle or a `data:` URI.
- A first version of this server did not proxy `/readyz`. The app then received its own HTML,
  and every signed-in user saw "Some Nexus services are unavailable" on a healthy system. No
  automated test noticed; a screenshot did. `production.spec.ts` now asserts the readiness
  response and the banner's absence, and flags any API path answered as HTML.
- The HTML document is rewritten per response for the nonce, so it has no ETag and is fetched
  in full on every load (about 1.4 kB).
- The production Compose file duplicates definitions; the parity script is the guard.
- `SSL_CERT_FILE` replaces the process's default trust store. A deployment that later enables
  an external model provider must mount a bundle with the public CAs as well.
- A second image must be built, scanned and released with each version. The pinned base must
  be bumped when nginx publishes a security release; CI's Trivy step fails when it is behind.
- nginx's error log (not the access log) prints the request line, including the query string,
  for requests it rejects. The only secret that travels in a query string is the invitation
  token on `/invite`, a static route that nginx doesn't reject; operators should still treat
  error logs as sensitive.

## Alternatives considered
- **Serve the app from the API (FastAPI static files).** Rejected: it changes backend behavior,
  couples releases, and puts header and caching policy into application code.
- **A Python proxy built from existing backend dependencies** (no new image). Rejected: a
  hand-written reverse proxy is the wrong place to economise; streaming uploads, timeouts and
  TLS are exactly what nginx is proven at.
- **Caddy.** Viable, and simpler for public certificates. Rejected for now: automatic
  certificate issuance calls out to an external service, which this local-first deployment
  avoids by default, and the team already documents nginx-style configuration.
- **`style-src 'unsafe-inline'`** instead of the nonce. Rejected: it would allow any injected
  style element, to accommodate one known library.
- **An override file on top of the development Compose file.** Rejected: see decision 7.
