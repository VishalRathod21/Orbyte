# ADR-0012: Access tokens, sessions, refresh rotation, CSRF and API keys

- **Status:** Accepted (design approved 2026-11-21; implemented in M1)
- **Date:** 2026-11-21

## Context
The platform serves a browser console (M8) and machine clients. It needs short-lived credentials,
revocation that takes effect immediately, protection against stolen refresh tokens, no tokens
readable by JavaScript beyond what is required, CSRF safety for anything using cookies, and API
keys that cannot escalate privileges.

## Decision

### Access tokens
- JWT signed with **Ed25519 (EdDSA)**, lifetime 15 minutes.
- Claims: `iss`, `aud`, `sub` (user), `tid` (tenant), `sid` (session), `iat`, `nbf`, `exp`, `jti`,
  plus the `kid` header.
- Verification:
  - the only accepted algorithm is EdDSA, so `none` and HS256 tokens are rejected;
  - every claim is required, the `kid` must be known, and 30 seconds of clock skew are allowed.
- Public keys are served at `/.well-known/jwks.json`.
- Tokens carry **no permissions**. Every request checks the session, user, tenant, membership and
  role permissions against the database in one indexed query (decision D4). Revocation therefore
  takes effect on the next request, without a token deny-list.

### Sessions and refresh tokens
- An `auth_sessions` row is the server-side session: one tenant, an absolute lifetime of 30 days,
  and revocation fields.
- Refresh tokens:
  - opaque 256-bit random values; only their SHA-256 hash is stored;
  - 7-day idle lifetime; **rotated on every use**.
- **Reuse detection:**
  - Presenting an already-used token revokes the whole session and writes the audit event
    `auth.refresh.reuse_detected`.
  - The token row is locked (`SELECT … FOR UPDATE`) inside the tenant-scoped transaction, so two
    concurrent refreshes cannot both succeed.
  - There is no grace window. As a trade-off, two browser tabs refreshing at the same instant can
    log the user out.
- `switch-tenant` starts a new session in the target tenant after checking membership.
- A password change revokes all other sessions in every tenant. Removing a member or changing their
  role revokes that member's sessions in the tenant.

### Cookies and CSRF
- Refresh token cookie (deployed): `__Secure-nexus_refresh`,
  `HttpOnly; Secure; SameSite=Strict; Path=/v1/auth`. It is never in a response body and never
  readable by JavaScript.
- The access token travels in the JSON body only and is kept in memory by the SPA. No endpoint
  except refresh and logout reads cookies, so only those two need CSRF protection.
- **Signed double-submit CSRF token:**

  ```
  csrf = b64url(r) "." b64url(HMAC-SHA256(NEXUS_CSRF_SECRET, "csrf.v1." || session_id || "." || r))
  ```

  `r` is 32 random bytes.
  - It is returned in the body of login, signup, refresh, switch-tenant and invitation acceptance,
    and set as the JavaScript-readable cookie `__Host-nexus_csrf`
    (`Secure; SameSite=Strict; Path=/`).
  - It is rotated on every refresh.
- **Validation algorithm**, on refresh and logout, before any state change:
  1. The `X-CSRF-Token` header equals the CSRF cookie (constant-time comparison).
  2. `Origin`, if present, is in `NEXUS_AUTH_ALLOWED_ORIGINS`. `Sec-Fetch-Site`, if present, is
     `same-origin`, `same-site` or `none`.
  3. The refresh cookie resolves to a session.
  4. The HMAC verifies against that session ID.

  Any failure returns 403 and writes the audit event `auth.csrf_failed`.
- **CSRF secret rotation (U4):**
  - New tokens are always signed with `NEXUS_CSRF_SECRET`.
  - `NEXUS_CSRF_PREVIOUS_SECRETS` only validates existing tokens during a rotation window; a token
    accepted by a previous secret is re-issued with the current one.
  - Old secrets are removed after the window.
  - Secrets and tokens are never logged.
- `NEXUS_AUTH_COOKIE_SECURE` defaults to `true` and is mandatory in staging and production.
  Without `Secure`, the `__Host-`/`__Secure-` prefixes are dropped.

### API keys
- Format `nx_live_<prefix>_<secret>`, sent in the `X-API-Key` header. Sending a key together with
  a bearer token returns 400. Only the prefix and a SHA-256 hash are stored, and the full key is
  shown once.
- Key roles are limited to `developer`, `member` or `viewer`, and never above the creating user's
  rank.
- Effective permissions are the role's permissions **∩ an allowlist** that never includes
  `apikeys:manage`, `members:manage`, `tenant:update`, `tenant:transfer_ownership` or `audit:read`.
- Routes declare their authentication class. The default is **user session only**, and API keys
  are opt-in per route. All API-key management endpoints are user-session-only, so a key can never
  create, rotate or revoke keys.

### Passwords and rate limiting
- Argon2id (OWASP parameters) with rehash on parameter change. Passwords are 12–128 characters.
- An unknown email still runs a dummy hash verification. Errors are generic.
- Login, signup and invitation acceptance are rate-limited in Redis.
  - **No account lockout (U3):** combined per-email, per-IP and per-(email, IP) windows with
    progressive, capped delays.
  - A successful login resets that pair's counter.
  - Errors are always generic. Exceeding a limit returns 429 with `Retry-After`.
- An audited operator CLI command (`nexus users reset-password`) is the M1 password-recovery path
  (U1). It uses an interactive hidden prompt only, requires a user and tenant context, revokes all
  sessions, and audits in the same transaction.
- **Fail-closed:** if Redis is unavailable, those endpoints return 503 with `Retry-After`
  (decision D9).

### Key management
- The active private key comes from `NEXUS_JWT_SIGNING_KEY` (a base64 PKCS#8 PEM) with
  `NEXUS_JWT_KEY_ID`. Previous public keys come from `NEXUS_JWT_PREVIOUS_PUBLIC_KEYS`.
- **Rotation:** deploy the new key with the old public key still listed; remove the old key after
  the access-token lifetime plus 60 seconds.
- **Compromise:** deploy a new key without the old one, so every access token is invalidated and
  clients refresh. If refresh tokens may also be exposed, run `nexus sessions revoke-all`.
- Keys are never committed. They are generated by `nexus keys generate-jwt`.

## Consequences
- Each request costs one indexed database query for authorization. That buys immediate revocation
  and no Redis cache-invalidation logic. Caching can be added in M9 if measurements justify it.
- The browser holds no long-lived credential readable by JavaScript.
- Machine clients get least-privilege keys that cannot manage identity.
- Strict refresh-reuse detection can occasionally log out a multi-tab user. Accepted for security.

## Alternatives considered
- **RS256:** larger keys and signatures, no benefit here.
- **HS256:** a shared secret, so no public verification. Rejected.
- **Stateless refresh JWTs:** cannot be revoked or rotated with reuse detection. Rejected.
- **Refresh token in the response body / localStorage:** exposed to XSS. Rejected.
- **A custom-header-only CSRF check:** weaker binding than a session-bound signed token. Rejected.
- **Fail-open rate limiting:** allows unlimited brute force during a Redis outage. Rejected
  (decision D9).
