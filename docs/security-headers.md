# Browser security policy (G2.19)

What the production `web` server sends, why, and the exceptions. Source:
`deploy/web/templates/` (`headers-common.inc.template`, `csp-app.inc`, `csp-html.inc`,
`csp-api.inc`). Decision record: [ADR-0037](adr/0037-production-web-server.md).

Everything here is checked against a running server, not against the configuration:

- `python scripts/verify_web.py https://<host> [--cafile ca.crt] [--http-port 80]`: 121 checks of
  headers, caching and routing, with no credentials.
- `frontend/tests/e2e/production.spec.ts`: the browser's view, including a tour of every page,
  dialog and theme that fails on any CSP violation or console error.

## Headers on every response

| Header | Value | Purpose |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | The browser never guesses a content type. |
| `Referrer-Policy` | `same-origin` | No URL of the app is sent to another site. |
| `X-Frame-Options` | `DENY` | Legacy twin of `frame-ancestors 'none'`. |
| `Cross-Origin-Opener-Policy` | `same-origin` | Other sites can't hold a window reference to the app. |
| `Cross-Origin-Resource-Policy` | `same-origin` | Other sites can't embed the app's files or API responses. |
| `Permissions-Policy` | camera, microphone, geolocation, payment, USB, sensors, screen capture, MIDI, autoplay and topics all `()` | The app uses none of them. Clipboard write (the copy buttons) is not restricted. |
| `Strict-Transport-Security` | `max-age=31536000` | **Only when the site is HTTPS** (`NEXUS_WEB_TLS_MODE=terminate` or `proxy`). |
| `Server` | `nginx` (no version) | |

### HSTS

- Sent only in the `terminate` and `proxy` modes. In `off` mode it is absent, and setting
  `NEXUS_WEB_HSTS_MAX_AGE` there stops the container: HSTS over plain HTTP is ignored by browsers
  and would only claim protection that isn't there.
- The plain-HTTP redirect (308) does not carry it either.
- No `includeSubDomains` and no `preload`: both affect host names Nexus doesn't own. Add them in
  your own proxy if your whole domain is HTTPS.
- When enabling HTTPS on a host name for the first time, start with
  `NEXUS_WEB_HSTS_MAX_AGE=300` and raise it once you're sure: browsers remember the value.

## Content-Security-Policy

Three policies, by what the response is.

### The app's files (`/assets/*`, `theme-init.js`, `favicon.svg`)

```
default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self';
connect-src 'self'; manifest-src 'self'; worker-src 'none'; object-src 'none'; frame-src 'none';
base-uri 'self'; form-action 'self'; frame-ancestors 'none'
```

### The HTML document (every application route)

The same, except `style-src 'self' 'nonce-<32 hex characters>'`.

### API responses (`/v1/*`, `/.well-known/*`)

```
default-src 'none'; frame-ancestors 'none'
```

JSON is data. If a browser were ever tricked into rendering an API response as a document, it
may load and run nothing.

### Why each directive is what it is

Derived from what the built app actually loads (checked in the browser: every resource comes
from the app's own origin):

| Directive | Value | Reason |
|---|---|---|
| `script-src` | `'self'` | All scripts are files of the build. The theme script is a file (`theme-init.js`) for this reason. No inline script, no `eval`. |
| `style-src` | `'self'` (+ nonce on the document) | All CSS is build output. See the exception below. |
| `font-src` | `'self'` | Fonts are self-hosted files. The build never inlines assets (`assetsInlineLimit: 0`). |
| `img-src` | `'self'` | Icons are inline SVG elements; the only image file is the favicon. The build contains no `data:` image. |
| `connect-src` | `'self'` | The API is same-origin. There is no other endpoint, analytics or error reporting. |
| `worker-src`, `frame-src`, `object-src` | `'none'` | The app has no workers, frames or plugins. |
| `base-uri`, `form-action` | `'self'` | An injected `<base>` or form can't redirect requests. |
| `frame-ancestors` | `'none'` | The app can't be framed (clickjacking). |

### The one exception, and a note

1. **A style nonce on the HTML document.** One dependency creates a `<style>` element at run
   time: the scroll lock behind Radix dialogs (`react-remove-scroll`). nginx generates 16 random
   bytes per response (`$request_id`), puts them in the document's CSP header and in
   `<meta property="csp-nonce" nonce="…">`, and the app hands the value to that library
   (`frontend/src/lib/cspNonce.ts`). Only an element carrying that response's nonce is allowed.
   - The nonce covers styles only. Scripts get no nonce.
   - It never comes from the caller: a client-supplied `X-Request-ID` is not used for it.
   - Cost: the document is rewritten per response, has no ETag, and is fetched in full on every
     load (about 1.4 kB).
   - Rejected alternative: `'unsafe-inline'` for styles.
2. **Inline `style` attributes set by scripts** are not affected by CSP (the policy governs
   markup and `<style>` elements, not the CSS object model), so layout libraries that set
   `element.style` work without any allowance.

### Things the app had to change to meet the policy (G2.19)

- **zod's `eval` probe.** zod compiles parsers with `new Function` when it can and probes for
  it; under this policy the probe is blocked and reported. The app's zod runs with
  `jitless: true` (`frontend/src/lib/zod.ts`, enforced by lint), which skips both.
- **Inlined fonts.** Vite inlined small font files as `data:` URIs, which `font-src 'self'`
  blocks. Inlining is off; `npm run size` fails the build if a stylesheet embeds a `data:` URI.

### The public landing page (G2.20)

The landing page runs under the same policy, unchanged. Its motion is CSS in a stylesheet of
the build plus data attributes; stagger positions and bar widths are set through the CSS
object model, which the policy doesn't restrict. It loads no font, image or script from
another origin and embeds no `data:` URI. A browser test scrolls the whole page, plays and
replays the preview, opens the mobile menu and switches theme under the production server and
fails on any violation.

## Caching

| Response | `Cache-Control` | Why |
|---|---|---|
| `/assets/*` (hashed names) | `public, max-age=31536000, immutable` | The name changes with the content. |
| HTML document | `no-cache` | It names the current assets and carries the nonce: always refetched. |
| `theme-init.js`, `favicon.svg` | `no-cache` | Unhashed names: revalidated with their ETag. |
| API responses | whatever the API sets, else `no-store` | Per-user data must not be stored by browsers or proxies. |
| `/_web/healthz`, proxy-generated errors | `no-store` | |

A missing file under `/assets/` is a real 404, never the app's HTML. A tab left open across a
release that then asks for a replaced chunk gets that 404, and the app shows "Reload to continue".

## Cookies

Set by the API (ADR-0012), unchanged by the proxy. In a deployed environment the backend
refuses to start unless they are `Secure`.

| Cookie | Attributes | Readable by scripts |
|---|---|---|
| `__Secure-nexus_refresh` | `HttpOnly; Secure; SameSite=Strict; Path=/v1/auth` | No |
| `__Host-nexus_csrf` | `Secure; SameSite=Strict; Path=/` | Yes, by design (double-submit CSRF token) |

No other cookie exists. Access tokens live in JavaScript memory only.
Verified in the browser against the production server: names, prefixes, every attribute, the
absence of any token in `localStorage`, `sessionStorage`, IndexedDB, Cache Storage or a service
worker, rotation of the refresh token, and refusal of the old token after logout.

## Other edge rules

- **Host header.** Requests for a host other than `NEXUS_WEB_SERVER_NAME` get 421 (plain HTTP)
  or a refused TLS handshake.
- **Client address.** `web` overwrites `X-Forwarded-For` and `X-Forwarded-Proto`; the API trusts
  them from `web`'s address only. A client-sent `X-Forwarded-For` has no effect (verified: the
  audit log records the address the proxy saw).
- **No compression of API responses** (compression side channels). Static text assets are
  gzip-compressed.
- **Request size.** 1 MB for JSON requests; the document upload accepts the backend's limit
  (10 MiB). Larger bodies get 413 in the API's error format.
- **Dotfiles** are never served.
- **Exposed API surface:** `/v1/*`, `/.well-known/*` (public keys) and `/readyz` (needed by the
  app's status banner; it names the four dependencies and whether each is healthy, with no
  addresses or credentials, and `web` shares one answer for 5 seconds). The API's `/healthz`,
  `/docs` and `/openapi.json` are not reachable (the last two are also disabled by the backend
  in production).

## Known limits

- No CSP reporting endpoint: violations are visible in the browser console and in the test
  suite only. Adding `report-to` needs an endpoint to receive reports.
- `Cross-Origin-Embedder-Policy` is not set: the app needs no cross-origin isolation.
- Trusted Types are not enforced.
- Security depends on TLS being configured correctly in front (`proxy` mode) or on the supplied
  certificate (`terminate` mode); Nexus can't verify either from inside.
