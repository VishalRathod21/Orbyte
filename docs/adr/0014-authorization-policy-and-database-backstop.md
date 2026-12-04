# ADR-0014: Authorization policy with a database backstop

- **Status:** Accepted (M1 step 6, 2026-11-22). The actorless-transaction clause is superseded by
  ADR-0015.
- **Date:** 2026-11-22

## Context
M1 step 6 requires role-based authorization with hard invariants:
- one role per membership;
- no self role changes;
- nobody assigns roles above their own authority, so an admin can never touch owners;
- the last owner can be neither demoted nor removed;
- API keys never exceed their restricted permissions or roles.

Checks only in the service layer have two weaknesses:
- a future code path can forget them;
- check-then-act logic cannot serialize concurrent requests. Two owners removing each other at
  the same moment can both pass an "another owner exists" check and leave the tenant ownerless.
  This race was reproduced in testing.

## Decision
- **Pure policy layer** (`nexus.core.security.authorization`):
  - framework-free functions over the server-resolved `Principal` plus database-loaded facts;
  - stable denial reasons;
  - `authorize(principal, permission, allow_api_key=False)` is the single permission gate.
- **Dependencies** (`nexus.modules.identity.deps`):
  - `require(permission, allow_api_key=False)` (unknown permissions fail at import time);
  - `current_principal` handles a user session or an API key, and sending both returns 400;
  - `current_user_principal` is for session-only routes. Every denial is audited
    (`authz.denied`) in an independent transaction.
- **Service operations** (`change_member_role`, `remove_member`) run the policy, apply the
  change, revoke the target's sessions in that tenant and write the audit row in **one
  transaction**. If the audit write fails, the change rolls back.
- **Database backstop** (migration 0006), using the transaction's actor (`app.user_id`):
  - **memberships:**
    - no self role change;
    - changing someone else's membership requires the actor's active role to grant
      `members:manage`, with both the old and the new role rank at or below the actor's rank;
    - the last-owner rule, serialized per tenant by `pg_advisory_xact_lock`;
  - **invitations and API keys:** the actor needs `members:manage` or `apikeys:manage`
    respectively, and the assigned role rank must be at or below the actor's rank.

  Transactions without an actor (system or task) skip the actor checks but never the last-owner
  rule.
- **API-key principals:**
  - format `nx_live_<12-char prefix>_<43-char secret>`; only `sha256(full key)` is stored;
  - verification is a pre-auth prefix lookup plus a constant-time hash comparison, followed by
    per-request database checks (key live, tenant active, role permissions);
  - forbidden permissions are always stripped, and API keys are denied on routes that don't opt
    in.
- **HTTP semantics:**
  - 401: not authenticated (missing, invalid or expired credentials; revoked session or
    membership; disabled user);
  - 403: authenticated but not permitted (missing permission, API key on a user-only route,
    suspended tenant);
  - 404: the resource isn't visible in this tenant (RLS hides it, so a cross-tenant ID is
    indistinguishable from a missing one);
  - 409: last-owner conflict;
  - 400: ambiguous credentials.

## Consequences
- The invariants hold for every code path and under concurrency. Proven by mutation tests:
  removing the advisory lock lets two concurrent owner removals both succeed.
- The service layer still gives clean errors; the triggers are a backstop and are translated to
  403/409.
- Self-demotion is impossible, even for an owner who wants to step down. A future
  ownership-transfer flow must promote the successor first; the new owner then demotes or
  removes the old one.
- System and task contexts can change memberships without the actor checks (but never orphan a
  tenant). Such code paths require review.

## Alternatives considered
- **Service-layer only:** cannot serialize concurrent removals; forgotten checks go unenforced.
  Rejected.
- **Serializable isolation for membership changes:** heavier, with retry handling everywhere. A
  scoped advisory lock is sufficient. Rejected.
- **Permissions in the JWT:** stale until expiry, which contradicts immediate revocation (D4).
  Rejected.
