# ADR-0017: Invitation lifecycle backstop, management API, and operator password reset

- **Status:** Accepted (M1 step 7, 2026-11-22; security review addendum the same day; approved by the owner). Extends ADR-0014/0015.
- **Date:** 2026-11-22

## Context
Step 7 adds the management API: tenant, members, roles, invitations, API keys and the audit log.
It also adds the operator command `nexus users reset-password` (U1). Two findings shaped it.

1. **Self-enrolment had no database link to an invitation.** Migrations 0006/0007 exempt
   "self-insert" from the authority ceiling so that signup and invitation acceptance work. In
   practice, any runtime transaction with a user actor could insert *its own* membership into the
   context tenant with **any role, owner included**, or reinstate its own revoked membership. No
   code did that outside signup. But invitation acceptance makes the path reachable from a public
   endpoint, and the requirement is that acceptance "cannot create unauthorized memberships".
2. **Re-inviting a removed member** needs one self role change: the old, revoked row comes back
   with the invited role. The 0006 rule "members cannot change their own role" rejects that.

## Decision
### 1. Migration 0009: invitation lifecycle backstop (0001–0008 untouched)
`nexus_membership_invariants()` is replaced in place, and `trg_invitations_lifecycle` is added.

- **Self-enrolment** means an actor creating, or reactivating, an *active* membership for itself.
  It is allowed only if one of these holds:
  - **invitation:** in this same transaction, the actor accepted a pending invitation of this
    tenant for exactly this role (`accepted_by = actor`, `role_id = NEW.role_id`,
    `accepted_at = now()`). The transaction timestamp ties the acceptance to the join, so an
    acceptance from an earlier transaction can't be reused;
  - **founding owner:** the tenant has no membership rows at all and the role is `owner`
    (signup, operator bootstrap). Rows are never deleted, so this only holds for a tenant
    created in that transaction.
- **Rejoining through an invitation** is the only self role change permitted.
- **Invitation lifecycle** (`BEFORE UPDATE OF accepted_at, accepted_by, revoked_at`):
  - **final:** an accepted or revoked invitation never changes again. This binds every role,
    the migration role included;
  - **acceptance:** only by the invited user (`accepted_by = app.user_id`), whose email equals
    the invitation's email, and only before `expires_at`. `accepted_at` is server-assigned;
  - **revocation:** needs `members:manage` and a rank at least the invited role's rank;
  - actorless runtime transactions fail closed. The migration role is exempt from the actor
    checks only, as in ADR-0015.
- Unchanged: the manager authority ceiling, actorless fail-closed, and the last-owner rule for
  every role. No table, column, grant or RLS changes.

### 2. Management API (plan §18.10)
- **Thin routers, rules in services.** `ManagementService` re-checks every route's permission with
  the same `authorize()` / `check_*` policy functions used by `require()`; there is no second
  policy implementation. Migrations 0006/0007/0009 enforce the invariants again.
- **API keys** reach only the opted-in reads: `GET /tenant`, `/members` and `/roles`. Everything
  else is session-only (403 for keys, audited as `authz.denied`).
- **Isolation:** every query runs under the caller's tenant context and filters on
  `nexus_ctx_tenant()`. Another tenant's id returns 404, the same as a missing id.
- **Transactions:** each mutation and its success audit event share one transaction; denials are
  audited independently (ADR-0013). Idempotent repeats change nothing and write no audit row:
  removing a removed member, revoking a revoked key or invitation, setting the current role.
- **Invitations:**
  - **token:** 256-bit, shown once, stored as SHA-256;
  - **use:** single-use and expiring (`NEXUS_INVITATION_TTL_SECONDS`);
  - **acceptance:** rate-limited per IP (fail-closed). Every bad-token case gets one generic 400.
    An existing account must present its current password;
  - **re-inviting:** if an expired, unresolved invitation exists for the same email, re-inviting
    supersedes it and audits it (`invitation.revoked`, reason `expired_superseded`).
- **API keys:**
  - **secret:** returned only in the 201 response (`Cache-Control: no-store`), stored as SHA-256;
  - **roles:** limited to developer, member or viewer (422 otherwise), and never above the creator;
  - **expiry:** optional; must be timezone-aware and between 5 minutes and 730 days ahead.
- **Tenant settings** are configuration, not a secret store. Keys that look like credentials are
  rejected (422). The limits are 8 KB and depth 5. Audit rows record changed key *names*, never
  values.
- **Audit log:**
  - owner/admin sessions only (`audit:read`; never API keys, per U6);
  - tenant rows only, so tenant-less rows stay invisible (U5);
  - newest first, with keyset cursor pagination and bounded, validated filters.

### 3. Operator password reset (U1)
- **Inputs:** the password comes from a hidden interactive prompt, asked twice; it is never a
  CLI argument or piped. A non-TTY stdin is refused. The operator names an email **and** a tenant
  (slug or id) where that user holds an active membership.
- **No new elevated context and no new `SystemPurpose`.** The write runs in the **target user's
  own self-scope** in that tenant, `TenantContext(tenant, user)`. RLS already grants that scope
  exactly what is needed: its own password hash (`users.id = app.user_id`) and its own sessions in
  every tenant (`auth_sessions.user_id = app.user_id`). A read-only lookup first resolves the
  tenant among the user's active memberships, in a self-only context (nil tenant id).
- **One transaction:** the hash update, revocation of all the user's sessions (their refresh
  tokens die with them) and the audit event `auth.password_reset_by_operator`. The audit row
  has `actor_type = operator`, a stable `actor_id = uuid5(namespace, OS login)` and details
  `{operator, sessions_revoked}`. If the audit write fails, nothing changes.
- **Trust boundary:** the command runs where the database credentials already live. It adds no
  HTTP surface and no platform-admin capability.

## Consequences
- A bug in a user-context code path can no longer place that user into a tenant, or back into
  one, without an accepted invitation for exactly that role.
- Test fixtures that self-insert members must go through an invitation, as production does.
  The trusted migration role is unaffected.
- An admin can't supersede an expired *owner* invitation; an owner has to re-invite (403
  otherwise). This is consistent with "admins never touch owners".
- `GET /members` exposes member emails to API keys holding `members:read`, as planned (§18.7).

## Alternatives considered
- **Set the revoked membership's role at invite time** so that acceptance is a plain status
  flip. No migration, but it mutates a revoked row before acceptance and leaves self-enrolment
  unbacked. Rejected.
- **A new `SystemPurpose` for the operator reset.** An elevated context has no `app.user_id`, so
  RLS would refuse the password write anyway. It would also widen the elevated surface. Rejected.
- **Accept invitations without an existing user's password** (token alone). Anyone holding the
  token could attach a victim account to a tenant. Rejected, as the plan requires.

## Security review addendum (2026-11-22): migration 0010
**Finding.** In 0009, acceptance trusted the transaction's actor (`app.user_id`). That setting is
transaction-local and **chosen by application code** when it opens a `TenantContext`. Any code
path that opened a context claiming to be the invitee could accept a pending invitation, and
then self-enrol, without the token. This was reproduced against real PostgreSQL as `nexus_app`.
The legitimate flow (token, then password) was bypassable at the database level.

**Fix: proof of possession (migration 0010; 0009 untouched).** `nexus_invitation_lifecycle()`
now also requires the raw token in the transaction-local setting `app.invitation_token`:
- it checks `sha256(convert_to(token, 'UTF8')) = OLD.token_hash` for exactly the row being
  accepted, then clears the setting;
- only the hash is stored, so nothing `nexus_app` can read yields a valid token. The capability
  can't be manufactured from database state, only presented by the token's holder;
- a missing, empty or wrong value is rejected (42501), and so are another invitation's token, the
  stored hash itself, and a value set in an earlier transaction.

The service sets the setting with a bound parameter, inside the acceptance transaction only.

**What the database now verifies, and where:**

| Property | Enforced by |
|---|---|
| Invitation exists and is pending | 0010: rejects if accepted or revoked (final for every role); the UPDATE targets one row by id under RLS `tenant_id = app.tenant_id` |
| Same tenant | invitations UPDATE RLS (`tenant_id = app.tenant_id`); 0009 `i.tenant_id = NEW.tenant_id` on the membership |
| Accepting user = invited email | 0010: `accepted_by = app.user_id` and `users.email = invitations.email` |
| Possession of the invitation secret | 0010: `sha256(app.invitation_token) = token_hash` |
| Role exactly the invited role | 0009: `i.role_id = NEW.role_id` |
| Consumed in the same transaction | 0010 assigns `accepted_at = now()`; 0009 requires `accepted_at = now()` (transaction start time) |
| Not expired | 0010: `expires_at > now()` at acceptance; `expires_at` is not updatable by `nexus_app` |
| No self-promotion | 0009: the exception applies only to a non-active → active transition; an active member can never change their own role, invitation or not |
| No other runtime path | `accepted_at`/`accepted_by` not insertable (column grants); trigger functions not executable by `nexus_app`; `session_replication_role` and `ALTER TABLE … DISABLE TRIGGER` refused to `nexus_app` |

**Residual (by design):** the database proves possession of the token, not the account
password. Argon2 can't run in SQL, so the existing-account password check stays in the service.
Holding the token is required in either case.

**Operator reset, cross-tenant scope (verified).** The authority comes from existing RLS clauses
only:
- `users_update`: `id = app.user_id`;
- `auth_sessions_update`: `tenant_id = app.tenant_id OR user_id = app.user_id`.

The `user_id` arm reaches the user's own sessions in every tenant and nothing else. Tests prove
the same context can't touch another user's password or sessions, sees only the user's own
sessions and membership in other tenants, and can't read other tenants' audit rows.
The single audit row lands in the named tenant only (audit INSERT requires
`tenant_id = app.tenant_id`). The other tenants' sessions show `revoked_reason =
password_reset_by_operator` but get no audit row there.
