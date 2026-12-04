# ADR-0015: Elevated database contexts; API keys revoked with their creator's membership

- **Status:** Accepted (M1 step 6 security closeout, 2026-11-22). Supersedes the actorless clause
  of ADR-0014.
- **Date:** 2026-11-22

## Context
A review of step 6 raised two findings.

1. **Actorless bypass.** Migration 0006's triggers took the actor from `app.user_id` and *skipped
   every actor check* when it was empty, on the assumption that such transactions are trusted
   system or task work. Two problems:
   - nothing restricted who could open such a context. Any code could build
     `TenantContext(actor_type=SYSTEM)`;
   - **API-key principals also have an empty `app.user_id`** (the key is the actor).

   The service layer already refuses membership changes from API keys, so nothing was
   exploitable. But the backstop silently trusted the very principals it should constrain, so a
   single forgotten service check would have let an API key or a background task re-role or
   remove members unchecked.
2. **Open question from step 6:** do API keys outlive their creator's membership? They did, so
   a removed member's automation kept working in the tenant they had left.

### Audit of elevated call sites (as of this ADR)

| Purpose | Where | Database effect | Precondition |
|---|---|---|---|
| `auth.refresh` | `IdentityService.refresh` | lock and rotate a refresh token; on reuse, revoke its session; touch the session; audit | refresh-token hash match (pre-auth) **and** session-bound CSRF HMAC |
| `auth.logout` | `IdentityService.logout` | lock the token, revoke its session, audit | same as above |
| `auth.csrf_failure_audit` | `IdentityService._locate_refresh` | one audit row (independent transaction) | refresh-token hash match |

None of these touches memberships, invitations or API-key roles. Celery tasks (`nexus.system.ping`,
`nexus.system.dependency_check`) open no database scope. No HTTP input selects the actor type,
user or purpose. Each context is built in service code from server-side state.

## Decision
1. **Application boundary.** `TenantContext` requires a `SystemPurpose` for `SYSTEM`, `TASK` and
   `OPERATOR` contexts and forbids a `user_id` on them, so an elevated context can never borrow a
   user's authority. API-key contexts can't carry a `user_id` or a purpose. The enum lists exactly
   the three purposes above, and a unit test pins that set: adding one is a reviewed change.
2. **Database boundary (migration 0007; 0006 left untouched).** `nexus_membership_invariants()`
   and `nexus_assignment_authority()` are replaced in place and **fail closed** when there is no
   user actor:
   - an actorless transaction cannot insert, re-role, revoke or reinstate a membership, or
     assign a role to an invitation or API key (SQLSTATE 42501);
   - **capability boundary:** the only exemption is a role that is a member of the table's owner
     role (`pg_has_role(current_user, relowner, 'MEMBER')`). In practice that is the migration
     role `nexus_owner` and superusers, which can already `ALTER TABLE … DISABLE TRIGGER`, so the
     exemption grants nothing new. The runtime role `nexus_app` is never exempt. HTTP requests
     and Celery tasks only ever connect as `nexus_app`;
   - **the last-owner rule applies to every role**, including the exempt ones, and is still
     serialized by the per-tenant advisory lock.
3. **Policy: a removed member's API keys are revoked.** When a membership is removed (by a
   manager, or by self-leave), every active API key that the user created *in that tenant* is
   revoked:
   - **same transaction:** `IdentityService._membership_change` revokes the keys (`UPDATE …
     RETURNING id` on the existing `api_keys.created_by`, which the composite FK
     `fk_api_keys_creator` ties to the membership), revokes the membership, ends the member's
     sessions, then writes `member.removed` (with `revoked_key_count`) and one `api_key.revoked`
     row per key;
   - **atomic:** a failure in any of these steps, including any audit write, rolls back all of
     them;
   - **attribution:** each `api_key.revoked` row records the tenant, the acting user, the key id
     (`resource_id`) and `details.created_by` / `details.membership_id`. The key row keeps its
     `tenant_id` and `created_by`. Nothing is deleted or transferred;
   - **scope:** other members' keys are untouched, and a role change does not revoke keys;
   - **backstop:** a 0007 `AFTER UPDATE OF status` trigger revokes any remaining keys for an
     `active → revoked` transition made by any other code path. It runs as the caller under RLS,
     and the memberships UPDATE policy already pins the same tenant;
   - **revocation is final:** a 0007 trigger rejects clearing or changing a set
     `api_keys.revoked_at`, for every role.
   - Revoked keys fail authentication on the next request, because the per-request check reads
     `revoked_at` and nothing is cached.

## Consequences
- The database backstop now constrains API keys and background work as strictly as users. Future
  tasks that must change memberships (none planned) need a user actor or a reviewed design.
- Operator tooling that changes memberships must connect as the migration role or carry a real
  user actor. The last-owner invariant still binds it.
- Removing a member can break automation that member created. That is intended: keys belong to
  the tenant, but their authority derives from a current member. A transfer feature is out of
  scope. Admins re-issue keys instead.
- Reinstating a member does not revive their keys.

## Amendment (2026-11-22, M2, ADR-0020)
- A new purpose, `task.budget_reconciliation`, bound to the `task` actor type, is approved for the
  reconciler's per-tenant tasks (added to `SystemPurpose` with the reconciler in M2 step 8).
- The reconciler's database authority does **not** come from an elevated `TenantContext`: it
  connects as the dedicated role `nexus_recon`, whose grants and `TO nexus_recon` policies limit it
  to the ledger tables, due-row leases, expiry outcomes, the freeze function and allowlisted audit
  events. It is a trusted cross-tenant service under the existing (unauthenticated) context
  setting.
- The dispatcher that claims due rows runs without a `TenantContext` and touches only
  `llm_attempt_due` through `nexus_recon`'s policies.

## Alternatives considered
- **Gate on `current_user = 'nexus_owner'` by name:** couples the function to a role name. The
  owner-membership test expresses the real capability. Rejected.
- **Revoke via a trigger only:** atomic, but the service could no longer attribute and audit each
  key. Kept as the backstop, not the primary path.
- **Keys outlive their creator (status quo):** leaves a removed member's credentials active in
  the tenant. Rejected.
- **Transfer keys to the remover:** a new authority path. Explicitly out of scope.
