# ADR-0016: Auth-session revocation is final

- **Status:** Accepted (M1 pre-step-7 hardening, 2026-11-22). Extends ADR-0015.
- **Date:** 2026-11-22

## Context
The step 6 closeout made API-key revocation irreversible (migration 0007) and flagged that
sessions were not covered. The runtime role `nexus_app` holds
`UPDATE (last_used_at, revoked_at, revoked_reason)` on `auth_sessions`. The only constraint,
`ck_auth_sessions_revocation`, requires the two revocation columns to be NULL *together*, so
clearing both reinstated a revoked session. A session revoked for refresh-token reuse, logout,
password change or a membership change could have been brought back by a single faulty or
compromised code path.

Every runtime revocation filters on `revoked_at IS NULL`, so no current code path reactivates a
session or rewrites its revocation record. None needed to change:

| Code path | Repository function | Reason written |
|---|---|---|
| Logout | `revoke_session` | `logout` |
| Refresh-token reuse | `revoke_session` | `refresh_reuse` |
| Tenant switch (old session) | `revoke_session` | `tenant_switch` |
| Password change (other sessions) | `revoke_other_user_sessions` | `password_changed` |
| Role change / member removal | `revoke_user_sessions_in_tenant` | `member_role_changed` / `member_removed` |
| Request bookkeeping | `touch_session` | (`last_used_at` only) |

## Decision
Migration 0008 adds `trg_auth_sessions_revocation_final`. It is a BEFORE UPDATE trigger on
`revoked_at` and `revoked_reason`, and fires only when `OLD.revoked_at IS NOT NULL`:
- **Reactivation is rejected:** setting either column to NULL raises `session revocation is final`
  (SQLSTATE 42501).
- **Repeated revocation is a safe no-op:** a new timestamp or reason is discarded, and the
  original `revoked_at` and `revoked_reason` are kept. The forensic record of when and why the
  session ended can't be rewritten, and an unguarded future revocation won't fail.
- **Unaffected:**
  - revoking an active session;
  - creating sessions;
  - rotating refresh tokens (which touches `refresh_tokens`, not session revocation);
  - `last_used_at` bookkeeping;
  - reading revoked sessions and auditing them.
- **Migration-owner behavior:** this is an *invariant*, like the last-owner rule and API-key
  finality, not an actor check. It therefore binds every role, including the migration role and
  superusers. ADR-0015's trusted-migration-role exemption covers actor checks only. A deliberate
  reversal needs explicit DDL (`ALTER TABLE ... DISABLE TRIGGER`) in a reviewed migration.
- The trigger function isn't executable by `nexus_app` directly. No table, column, grant or RLS
  changes.

Why a no-op on re-revocation, when API keys raise an error? Session revocation has several
independent triggers (reuse detection, logout, password change, membership change) that can race
or overlap, so idempotence is required. API keys have a single revocation path, which is guarded.

## Consequences
- Revocation is now permanent at the database level for both credential types.
- A user whose session was revoked must log in again, which creates a new session. That was
  already the intended behavior.
- A future "restore session" feature would need a new ADR and migration. None is planned.

## Alternatives considered
- **Reject any change to a revoked row's revocation columns (the API-key behavior):** makes
  overlapping revocations fail. Rejected for sessions.
- **Column-level REVOKE of UPDATE (revoked_at):** would block legitimate revocation too. Rejected.
- **Service-layer validation only:** not enforced by the database. Rejected per requirement.
