# Identity, access and audit (M1)

How users, organizations (tenants), sessions, API keys and the audit log work. The binding design
is [IMPLEMENTATION_PLAN.md §18](IMPLEMENTATION_PLAN.md); decisions are in ADR-0011 to ADR-0018.

## Concepts
- **Tenant (organization).** All data belongs to one tenant. Isolation is enforced by
  PostgreSQL row-level security (RLS), *forced* on every table, and by explicit tenant filters
  in every query.
- **User.** A global account (email + Argon2id password) that can be a member of several
  tenants.
- **Membership.** A user's single role in a tenant (`active` or `revoked`).
- **Principal.** The identity behind a request: a *user session* or an *API key*. It's rebuilt
  from the database on **every** request: session, user, membership, tenant status and role
  permissions. Nothing is cached, and tokens carry no permissions.

## Roles and permissions
System roles (fixed ids, seeded by migration 0003; the full matrix is in plan §18.4a):

| Role | Rank | Summary |
|---|---:|---|
| owner | 100 | Everything, including ownership transfer. |
| admin | 80 | Administers members, settings, API keys and the audit log; can't touch owners. |
| developer | 60 | Builds agents/tools/gateway settings; manages API keys. |
| member | 40 | Uses documents, chat and agents. |
| approver | 30 | Decides human-in-the-loop approvals; otherwise read-only. |
| viewer | 10 | Read-only. |

Invariants (service checks **and** database triggers, migrations 0006, 0007 and 0009):
- **No self role change.**
- **Authority ceiling:** you can only assign, change or remove roles at or below your own rank.
- **Last owner:** the last active owner can't be demoted or removed (serialized per tenant).
- **Actorless contexts fail closed:** API keys, tasks and system work can never change memberships
  or assign roles.
- **Joining needs an invitation:** joining a tenant requires an invitation accepted in the same
  transaction, for exactly that role, by the invited user holding the raw token. The only other
  way in is as the founding owner of a brand-new tenant.

## Sessions and tokens
| Item | Lifetime | Where it lives |
|---|---|---|
| Access token (EdDSA JWT) | 15 min (`NEXUS_ACCESS_TOKEN_TTL_SECONDS`) | JSON body only; keep it in memory |
| Refresh token (opaque, 256-bit) | 7 days idle, 30 days absolute | `HttpOnly; Secure; SameSite=Strict` cookie on `/v1/auth`; stored as SHA-256 |
| CSRF token (session-bound HMAC) | rotated on every refresh | JSON body and a JS-readable cookie; send as `X-CSRF-Token` |

**Flows (`/v1`):**
- `POST /auth/signup` (disabled unless `NEXUS_SIGNUP_ENABLED=true`): creates the tenant, the user
  as founding owner, and a session.
- `POST /auth/login` `{email, password, tenant_slug?}`. The error is always the generic "invalid
  credentials", and it's rate-limited per IP and per (email, IP) with progressive delays. If
  Redis is down it returns 503 (fail-closed).
- `POST /auth/refresh` (refresh cookie + CSRF header): rotates the refresh token.
  **Reuse of an old token revokes the whole session.**
- `POST /auth/logout` (refresh cookie + CSRF): revokes the session.
- `POST /auth/switch-tenant` `{tenant_id}`: a new session in a tenant where you're a member; the
  old session is revoked. Non-member tenants answer 404, indistinguishable from nonexistent.
- `POST /me/password`: revokes all your *other* sessions in every tenant.

**Revocation is immediate and final.** Every request re-reads the session. Revoked sessions
(migration 0008) and revoked API keys (0007) can never be reactivated, not even by the migration
role.

## Endpoint authentication classes
| Class | Endpoints |
|---|---|
| Public | `/healthz`, `/readyz`, `/.well-known/jwks.json`, `POST /v1/auth/signup`, `POST /v1/auth/login`, `POST /v1/invitations/accept` |
| Refresh cookie + CSRF | `POST /v1/auth/refresh`, `POST /v1/auth/logout` |
| User session only | `switch-tenant`, `/v1/me*`, `PATCH /v1/tenant`, `PATCH`/`DELETE /v1/members/{id}`, `/v1/invitations` (create/list/revoke), all `/v1/api-keys`, `GET /v1/audit-log` |
| Session **or** API key | `GET /v1/tenant`, `GET /v1/members`, `GET /v1/roles` |

Responses:
- **401:** not authenticated.
- **403:** authenticated but not allowed. This includes API keys on session-only routes and
  suspended tenants.
- **404:** not visible in your tenant, identical for another tenant's id.
- **400:** both a bearer token and an API key were sent.

`tests/integration/test_m1_closeout.py` fails if a route is added without a class.

## Invitations
1. **Create:** a manager (`members:manage`, rank at least the invited role's) calls
   `POST /v1/invitations` `{email, role}`. The response contains the **token, shown once**; only
   its SHA-256 is stored. No email is sent in M1; deliver the token yourself.
2. **Accept:** `POST /v1/invitations/accept` `{token, password, full_name?}`. It's public,
   rate-limited per IP, and every bad-token case gets the same 400.
   - An **existing account** must give its current password.
   - A **new account** sets a password (12–128 characters).
   - **One transaction:** the account, the acceptance, the membership, the session and the audit
     event.
3. **Database proof (migrations 0009/0010):** acceptance requires `app.user_id` = the invited
   user, their email = the invitation's, not expired, still pending, and **proof of the raw
   token** (`sha256(app.invitation_token) = token_hash`). A database context that merely claims
   to be the invitee can't accept.
4. **Final states:** invitations are single-use and expiring. Accepted and revoked are final.
   Re-inviting an email with an expired invitation supersedes it.

## API keys
- **Format:** `nx_live_<prefix>_<secret>`. Shown **once** in the 201 response (`Cache-Control:
  no-store`); stored as SHA-256 with the prefix in clear.
- **Roles:** developer, member or viewer only, never above the creator. Optional expiry, between
  5 minutes and 730 days.
- **Permissions:** effective permissions are the role's minus a forbidden set. A key can never
  hold `apikeys:manage`, `members:manage`, `tenant:update`, `tenant:transfer_ownership` or
  `audit:read`.
- **Managing keys is session-only** (`apikeys:manage`): a key can't create, list or revoke keys.
- **Revocation:** takes effect on the key's next request and is final. Removing a member revokes
  every key they created, with one audit row per key (ADR-0015).

## Audit log
- **Append-only:** triggers reject UPDATE, DELETE and TRUNCATE for every role.
- **Same transaction for changes:** security-sensitive changes write their audit row in the same
  transaction. If the audit write fails, the change rolls back.
- **Rejections are audited independently:** failed login, denied authorization, CSRF failure,
  refresh-token reuse, rate limiting and rejected tasks are written in their own transaction, so
  the rejection stands even if auditing fails.
- **No secrets in details:** details are redacted for secret-like keys and patterns, and capped at
  8 KB. A test drives every credential flow and checks that no password, token, key, CSRF value
  or signing key reaches logs, error bodies or audit rows.
- `GET /v1/audit-log` (owner and admin sessions; never API keys): newest first, with filters
  `action`, `actor_id`, `outcome`, `resource_type`, `resource_id`, `from` and `to`, and cursor
  pagination. Tenant-less pre-authentication events aren't exposed (no platform-admin API in
  M1).

## Security boundaries
- **Database roles:**
  - `nexus_owner` runs migrations only;
  - `nexus_app` is the runtime role: no superuser, no RLS bypass, doesn't inherit roles, no
    `CREATE`, no `DELETE`/`TRUNCATE` on any table, column-level write grants only.

  Catalog-wide tests run against a database created at head **and** one upgraded from the M0
  baseline.
- **Context gateway:** application code reaches the database only through `TenantDatabase`
  scopes. A runtime guard rejects any statement outside a scope.
- **Defined threat boundary:** RLS protects against application bugs, not against someone
  executing arbitrary SQL as `nexus_app`. Keep queries parameterized; the ruff `S608` rule
  enforces it.
