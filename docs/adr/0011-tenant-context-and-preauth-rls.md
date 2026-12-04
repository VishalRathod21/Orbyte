# ADR-0011: Tenant context enforcement and pre-authentication RLS lookups

- **Status:** Accepted (design approved 2026-11-21; implemented in M1). Refines ADR-0002.
- **Date:** 2026-11-21

## Context
ADR-0002 chose a shared schema with PostgreSQL Row-Level Security keyed on a per-transaction
setting. Four problems remained.

1. **Lookups before authentication.** Login (find a user by email), refresh (find a token by its
   hash), API-key authentication (find a key by its prefix), invitation acceptance and the tenant
   picker all run *before* a tenant is known. Under strict tenant RLS they would see nothing.
2. **Context leakage.** Pooled connections are reused across requests. A setting that outlives its
   transaction would leak one tenant's context into another tenant's request.
3. **Bypass by accident.** Code using the raw SQLAlchemy session factory would run with no tenant
   context. RLS makes such queries fail closed, but the mistake should be caught loudly and early.
4. **Fail-closed semantics.** `current_setting('app.tenant_id')` raises when unset, while a
   malformed value raises a cast error. Errors are noisy, and they are inconsistent between the
   unset and malformed cases.

The obvious fix for (1) is functions that run with elevated rights, owned by a role with
`BYPASSRLS`. That would put an RLS-bypassing role in the system and change the M0 database
bootstrap.

## Decision

### Context establishment
- `nexus.core.tenancy` is the only database entry point for application code:
  - `scoped_session(TenantContext)`: a read-write transaction that sets `app.tenant_id` and
    `app.user_id` with `set_config(name, $value, true)`. The settings are transaction-local, use
    bind parameters, and reset automatically at COMMIT or ROLLBACK.
  - `preauth_session(PreauthLookup)`: a `READ ONLY` transaction that sets exactly one
    `app.preauth_*` setting.
- SQL helper functions (`STABLE`, inlineable) read the context:
  - `nexus_ctx_uuid()` returns NULL for unset **or malformed** values;
  - `nexus_preauth(name)` returns NULL unless both authenticated settings are unset.
- A missing context therefore yields zero rows and rejected writes, never an error and never data.

### Pre-authentication capability policies (no BYPASSRLS)
- Each pre-auth lookup is a separate **SELECT-only** policy clause that matches by **equality** a
  value the caller already holds:

  | Setting | Table it applies to |
  |---|---|
  | `preauth_email` | `users` |
  | `preauth_refresh_token_hash` | `refresh_tokens` |
  | `preauth_api_key_prefix` | `api_keys` |
  | `preauth_invitation_token_hash` | `invitations` |
  | `preauth_user_id` | the user's own active memberships and their tenants |

- The pre-auth clauses are inert whenever an authenticated context is set, so they can never widen
  a tenant query.
- `preauth_user_id` can only be set by code holding a `VerifiedCredential` value. That type is
  constructed only after an Argon2 password check or invitation-token verification.
- The authenticated principal exists only after verification: the password check, refresh-token
  state checks, or a constant-time API-key hash comparison. All writes then happen in a **new**
  `scoped_session` that re-reads and locks the authoritative row.

### Enforcement in depth
1. **import-linter:** modules, API and tasks cannot import `nexus.core.db` or
   `sqlalchemy.ext.asyncio`.
2. **Container:** the session factory is not exposed; `container.db` is the gateway.
3. **Runtime guard:** a `before_cursor_execute` listener raises `UnscopedDatabaseAccessError` for
   statements on connections that are not inside a tenancy scope. The health check uses an explicit
   probe scope.
4. **Database:** `ENABLE` + `FORCE` RLS on every tenant table. A catalog test fails CI when any
   table with a `tenant_id` column lacks it.

### Tenant-less audit-only scope (approved 2026-11-21, M1 step 5)
- `TenantDatabase.audit_only(capability)` is a read-write transaction with **no** tenant, user or
  pre-auth setting, used only for audit events that have no tenant (e.g. a failed login for an
  unknown email).
- **Guard (table-level, owner's choice):** only statements starting with
  `INSERT INTO audit_log (` and containing no `;` are allowed. Everything else raises
  `UnscopedDatabaseAccessError`, including SELECT and set_config.
- **Database:** with no context, RLS lets `nexus_app` insert only `tenant_id IS NULL` audit rows.
  Every tenant table returns zero rows and rejects writes.
- **Who may call it:** it requires an `AuditOnlyCapability`, obtainable only from
  `nexus.core.audit_capability`. An import-linter contract forbids importing that module from
  the API, tasks, entrypoints and the identity module; the audit module is its only consumer.

### Cross-tenant references
Children of tenant-owned rows use composite foreign keys `(tenant_id, parent_id)`. Role references
are checked by triggers (`role.tenant_id IS NULL OR = row.tenant_id`). Foreign-key checks bypass
RLS, so without this a row could point at another tenant's data.

## Consequences
- No `BYPASSRLS` role exists, and the M0 roles and `bootstrap.sql` are unchanged.
- Every pre-auth path is read-only at the database level, so a bug in a pre-auth path cannot write.
- Pooled connections cannot carry context between transactions. Tests use a one-connection pool
  covering commit, rollback and exception paths.
- **Threat-model boundary:** RLS protects against *application bugs* (missing filters, wrong IDs,
  forgotten context). It does **not** protect against an attacker who can execute arbitrary SQL as
  `nexus_app`, because they could call `set_config` themselves. The defenses for that are
  parameterized queries only (SQLAlchemy; ruff `S608`) and least-privilege grants (no DELETE or
  TRUNCATE on identity tables, append-only audit).
- Exposing a user's own memberships and sessions across tenants (`user_id = app.user_id`) is
  deliberate. It is the user's own data, needed for the tenant picker and global session
  revocation.

## Amendment (2026-11-22, M2 migration 0011, ADR-0020)
- **SECURITY DEFINER, as an exact allowlist.** M1 had no definer code. 0011 adds eight definer
  functions for budget accounting, owned by the NOLOGIN role `nexus_ledger`, each with
  `search_path = pg_catalog, public, pg_temp`, schema-qualified names, no dynamic SQL, a check of
  its own trigger context, and EXECUTE for nobody except the two named grants. The catalog test
  asserts the exact set, owner, settings and ACL.
- **`pg_trigger_depth()` is never an authorization mechanism** (it is true inside any trigger). No
  policy uses it; the catalog test enforces this.
- **Advisory locks are transaction-level only** (`pg_advisory_xact_lock*`), released at commit or
  rollback; pooled connections can't leak them.
- Definer trigger code re-checks `NEW.tenant_id = nexus_ctx_tenant()` before taking any lock,
  because BEFORE triggers run ahead of RLS `WITH CHECK`.
- The threat-model boundary above is unchanged: `nexus_ctx_tenant()` parses a self-chosen setting
  and does not authenticate tenant identity.

## Alternatives considered
- **Elevated-rights functions owned by a `BYPASSRLS` role:** an RLS-bypassing role in the system
  (a high-value target) and a change to the M0 bootstrap. Rejected.
- **Identity tables outside RLS:** any bug in an identity query could read every user, token or
  key. Rejected.
- **`current_setting()` raising on an unset context:** fails closed, but noisily and inconsistently
  for malformed values. Replaced by NULL-returning helpers (zero rows).
