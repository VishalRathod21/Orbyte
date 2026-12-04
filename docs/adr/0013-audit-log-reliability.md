# ADR-0013: Audit log reliability and append-only semantics

- **Status:** Accepted (design approved 2026-11-21; implemented in M1)
- **Date:** 2026-11-21

## Context
Security-sensitive actions (role changes, member removal, API-key creation and similar) must leave
a trustworthy trail. Two failure modes matter:
- an action that succeeds while its audit record is lost;
- a rejection (failed login, permission denial) whose record disappears because the request's
  transaction rolls back.

The trail itself must also be impossible to rewrite through the application.

## Decision
- **State-changing security actions** write their audit row **in the same transaction** as the
  action:
  - signup, login success, logout, session revocation, tenant switch, password change;
  - tenant update, role change, member removal;
  - invitation create/accept/revoke, API-key create/revoke.

  If the audit insert fails, the transaction rolls back and the request fails with 500. An action
  can never succeed without its record.
- **Rejections and detections** write in an **independent transaction**, so they persist although
  the request fails:
  - login failure, rate-limited, rate limiter unavailable;
  - `authz.denied`, `auth.csrf_failed`, `auth.refresh.reuse_detected`.

  If that write fails, the rejection still stands (fail-closed). An ERROR-level structured log
  `audit_write_failed` (metadata only) is the secondary record. For refresh-token reuse, the
  session revocation and its audit share one transaction; if it fails, the response is 503 and a
  CRITICAL log is emitted.
- **Append-only:**
  - `nexus_app` has only INSERT and SELECT on `audit_log` (no UPDATE, DELETE or TRUNCATE).
  - RLS lets a tenant read only its own rows.
  - Rows with a NULL `tenant_id` (events with no tenant, such as a failed login for an unknown
    email) are insertable but readable by no tenant.
- **Implementation (migration 0005):**
  - UUIDv7 key; `created_at` set by the server only.
  - Append-only triggers reject UPDATE, DELETE and TRUNCATE for every role, so even the owner
    can't rewrite history without a reviewed migration that drops them.
  - NULL-tenant inserts are allowed only from transactions without an authenticated context.
- **Tenant-less events (step 5):** written through the approved audit-only scope (ADR-0011).
  Failed-login events record the **normalized email** in `details` (owner decision, 2026-11-21)
  for credential-stuffing investigations. The rows are unreadable through the API. Passwords are
  never recorded.
- **Content rules:** actor, action, resource, outcome (`success`, `failure` or `denied`), request
  ID, IP, user agent, and `details` bounded to 8 KB. Secrets are never recorded: a structlog
  redaction step applies, and tests assert that no raw token appears in audit rows or logs.

## Consequences
- An audit outage blocks security-sensitive changes. That is deliberate: integrity over
  availability.
- Rejections are recorded even under failure, so brute-force and probing attempts remain visible.
- Platform-level viewing of NULL-tenant events requires future platform-admin tooling, which is out
  of scope for M1.

## Amendment (2026-11-22, M2 migration 0011, ADR-0020)
- **New gateway events:** `gateway.budget_overrun` and `gateway.budget_invariant_violation` /
  `_unconfirmed` (written by the ledger's definer code, same transaction as the change),
  `gateway.budget_unfrozen` (operator, same transaction), and the reconciler's
  `gateway.budget_denied` (aggregated), `gateway.budget_denied_counts_lost`,
  `gateway.budget_invariant_unverified` and `gateway.reconciliation_stuck`. Platform-scoped events
  have `tenant_id` NULL.
- **Restrictive policies for the two new roles.** M1's permissive `audit_log_insert` has no `TO`
  clause and also applies to them, so 0011 adds a permissive `WITH CHECK (true)` for
  `nexus_recon`/`nexus_ledger` and restrictive policies (action allowlist, actor type, and a tenant
  plus real-resource check via `nexus_gateway_audit_scope_ok()`). M1 policies and grants are
  unchanged; `nexus_app` is unaffected.
- **Denial-count loss policy:** the first denial per (tenant, scope, budget, window, principal) per
  one-minute bucket is written immediately; later denials are counted in Redis and flushed as one
  aggregate row; if Redis loses counts, up to about 2 minutes of additional counts per bucket can
  be lost, and a `gateway.budget_denied_counts_lost` marker row is written.
- **Trust boundary:** the reconciler can write allowlisted events for any real tenant whose
  resources it names (ADR-0020 §7, test TA-17). Append-only semantics bind it like every role.

## Alternatives considered
- **Asynchronous audit via a queue:** the action can succeed while the event is lost. Rejected for
  security events (it may suit high-volume, non-security telemetry later).
- **Logs only:** mutable, not queryable per tenant. They are kept only as the secondary record.
- **Database triggers writing audit rows:** they hide the semantics and can't capture request
  metadata such as IP, request ID and actor type cleanly.
