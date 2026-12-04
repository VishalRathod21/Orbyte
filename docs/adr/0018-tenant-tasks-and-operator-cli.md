# ADR-0018: Tenant-aware background tasks and the step 8 operator CLI

- **Status:** Accepted pending owner review (M1 step 8, 2026-11-22). Extends ADR-0011/0015.
- **Date:** 2026-11-22

## Context
Step 8 delivers `tenant_task` (plan §3.1, §18.2) and the operator commands `bootstrap-tenant`,
`sessions revoke-all` and `keys generate-jwt` (plan §18.9, §18.11 step 8). Three constraints
from earlier ADRs shape them:
- every database statement runs in a `TenantDatabase` scope (ADR-0011);
- elevated contexts need a reviewed `SystemPurpose` and never carry a user (ADR-0015);
- there is no platform-admin capability in M1 (U5).

## Decision
### 1. Two new purposes, each bound to one actor type (security review)
| Purpose | Actor | Used by | Database reach |
|---|---|---|---|
| `task.tenant_diagnostic` | `task` | `nexus.tenant.diagnostic` (read-only) | RLS: its tenant only; no `app.user_id`, so 0007/0009 refuse membership, role and invitation changes |
| `operator.session_revocation` | `operator` | `nexus sessions revoke-all` | RLS: `auth_sessions` and `audit_log` of the named tenant |

`PURPOSE_ACTORS` now binds every purpose to exactly one actor type, and `TenantContext` rejects
any other pairing:
- a task can't run under an auth or operator purpose;
- request code can't borrow a task or operator purpose.

A unit test pins both the purpose set and the bindings. Adding either remains a reviewed change.

### 2. `tenant_task`
- **Declaration.** `@tenant_task(name="nexus.tenant.…", purpose=<task purpose>,
  enqueue_permission=<catalog permission | None>)`. A wrong prefix, a non-task purpose, an
  unknown permission or a duplicate name fails at import. Policies are kept in a registry keyed
  by task name, the stable wire contract.
- **Enqueue boundary.** `enqueue_tenant_task(task, principal, **payload)`:
  - the tenant id comes from the server-resolved `Principal`;
  - the declared permission is checked with `authorize()`, and API keys are refused unless the
    task opts in;
  - identity or context keys in the payload (`tenant_id`, `user_id`, `purpose`, `actor_*`,
    `session_id`, …) are refused;
  - a task with `enqueue_permission=None` can't be enqueued by any principal.
- **Execution boundary.** Nothing in the message is trusted:
  1. keyword arguments only, and a canonical, non-nil UUID string as `tenant_id`, both checked
     before any database access;
  2. the tenant must exist and be active, read in the task's own context;
  3. only then the rest of the payload.

  Every database transaction is a fresh scope `TenantContext(tenant, TASK, purpose)` that
  re-checks the tenant first. The body receives a `TenantTaskContext`, never a user, principal
  or raw engine.
- **Failure classes.**

  | Class | Examples | Handling |
  |---|---|---|
  | Rejection | bad or unknown tenant, inactive tenant, reserved key, positional arguments, bad idempotency key | `Reject(requeue=False)` sends it to `dlq.<queue>`. Never retried. Audited `task.rejected` (independent transaction; in the tenant when it really exists, otherwise tenant-less). |
  | Transient | lost database or Redis connection, `TransientTaskError` | Retried with exponential backoff up to `max_retries`. Each attempt re-validates from scratch. |
  | Other | bugs, constraint violations | Task fails (acknowledged, not redelivered). The transaction rolls back. |
- **Duplicate delivery** (RabbitMQ is at-least-once with `acks_late`). Task bodies must be
  idempotent (plan §2.3). With an `idempotency_key`, the framework adds:
  - a per-tenant Redis lock (`nexus:tt:{tenant}:{task}:{key}:lock`, compare-and-delete release),
    so there are no concurrent duplicates;
  - a completion marker, so a later duplicate replays the recorded result instead of rerunning.

  Keys are tenant-namespaced. If Redis is unavailable, that's transient: retry, never run
  unguarded.
- **Context lifecycle.** Contexts are transaction-local and the pool clears the scope marker on
  check-in (ADR-0011). Tests run the worker on a **single pooled connection**: a crash
  mid-transaction in tenant A rolls back its partial write, and the next task (tenant B) on that
  connection sees only B.

### 3. Operator commands
- **`nexus bootstrap-tenant --slug --name --owner-email [--owner-name]`** (plan D3):
  - **one transaction:** tenant, owner user (if new), founding-owner membership and the audit
    event `tenant.bootstrapped` (actor `operator`);
  - **database path:** the same as signup (the owner's self-scope in the new tenant), so
    migration 0009's founding-owner rule applies: an empty tenant and the owner role. That makes
    exactly one founding membership possible, and a tenant with members can't be bootstrapped
    again;
  - **new account:** the password comes from the interactive prompt (TTY required, asked twice).
    An existing account is attached without asking for or changing its password; disabled
    accounts are refused;
  - **rerun:** the same slug and owner is a no-op (`created=False`, no writes). A slug taken by
    anyone else is refused, and a concurrent race on one slug creates exactly one tenant;
  - reserved and malformed slugs are refused before any write.
- **`nexus sessions revoke-all --tenant <id> (--email E | --yes)`:**
  - **context:** `TenantContext(tenant, OPERATOR, operator.session_revocation)`, with no user
    identity;
  - **scope:** revokes every active session in **that tenant**, or one member's (`--email`).
    Revoking a whole tenant needs `--yes`;
  - **one transaction:** the revocations plus one audit row in that tenant
    (`auth.sessions_revoked_by_operator`, with the operator, scope and count);
  - **finality:** reruns only revoke what's still active (migration 0008).
- **`nexus keys generate-jwt [--kid]`** prints `NEXUS_JWT_KEY_ID`, `NEXUS_JWT_SIGNING_KEY` and the
  public key for rotation to **stdout only**, with a stderr warning. It never logs and needs no
  settings.
- **Common to all three:** no secret is ever a CLI argument (argparse rejects
  `--password`-style options), and refusals and failures exit non-zero with a safe message.

## Consequences
- `revoke-all` is **per tenant**. §18.9's "revoke all sessions" after a refresh-token exposure means
  running it for each affected tenant id (from deployment inventory). RLS offers no cross-tenant
  enumeration and platform-admin tooling is deferred (U5). A fleet-wide sweep would need that
  capability, not a widened runtime context.
- `revoke-all` takes tenant **ids**, not slugs. Resolving a slug would need a context the
  operator path deliberately doesn't have; `bootstrap-tenant` prints the id.
- Existing tests that used an auth purpose for "some task or operator context" now use the
  purpose bound to that actor type.

## Amendment (2026-11-22, M2, ADR-0020)
- **Reconciler tasks** (step 8) use `tenant_task` with the new purpose `task.budget_reconciliation`
  (task actor) but run under the `nexus_recon` role, in a separate `reconciler` process. Its
  dispatcher runs every 60 s, leases due rows for 5 minutes, and stops claiming a row after 10
  claims (`gateway.reconciliation_stuck`). Invariant detection runs every 15 minutes; denial
  aggregates are flushed every 60 s.
- **New operator commands** (steps 2 and 8): `nexus catalog load` / `activate`,
  `nexus platform-budget load` / `activate` and `nexus budgets unfreeze` run with **migration
  credentials** (not `nexus_app`), because they change platform configuration or override a
  freeze. Each is audited.

## Alternatives considered
- **Tenant id from the task payload, trusted.** The plan's original wording. Rejected: anyone
  able to publish could target any tenant. The id is validated and the tenant re-checked on
  every transaction.
- **Run tasks as the user who enqueued them.** It would carry user authority into background
  work. Rejected (ADR-0015: elevated contexts never borrow a user).
- **Global `revoke-all` via the migration role.** An unscoped, owner-level application session.
  Rejected.
- **Bootstrap in an operator context.** Actorless membership inserts are refused by 0007 and
  `users` inserts need `app.user_id`. The signup path is the existing, reviewed one.
