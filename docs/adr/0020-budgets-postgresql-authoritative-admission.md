# ADR-0020: Budgets and accounting: PostgreSQL-authoritative admission (B1)

- **Status:** Accepted (M2 contract approved 2026-11-22). Database layer implemented in M2 step 1
  (migration 0011); catalog and platform-budget loading, activation and operator unfreeze in step 2
  (`nexus catalog`, `nexus platform-budget`, `nexus budgets unfreeze`); the gateway, reconciler and
  management API use it from steps 4–9.
- **Date:** 2026-11-22
- **Supersedes:** the Redis budget counters of plan §4.3 and §6.2 ("Redis `INCRBYFLOAT`, reconciled
  from `llm_requests`").

## Context
Every model call costs money. A tenant's budget, an API key's budget and the platform's mandatory
ceiling must hold under concurrency, crashes, retries and fallbacks. Eight review rounds compared a
Redis-authoritative design (A) with PostgreSQL-authoritative designs (B). Under A the application
chooses which Redis keys to reserve against and how much, and PostgreSQL can only check afterwards.
A systematic fault (for example a code path that always omits the API-key budget) overspends on
every request through that path, so A has no enforceable bound.

## Decision

### 1. PostgreSQL is the only budget authority
Inserting an `llm_attempts` row **is** the admission. The `BEFORE INSERT` trigger
`nexus_llm_admit()`:
1. refuses an attempt whose tenant differs from the transaction's tenant context, before any lock;
2. takes the advisory locks F (shared) and T(tenant) (shared);
3. reads the active catalog version and platform budget version;
4. computes the reservation from the catalog (section 3);
5. derives **every** applicable counter from database state: platform day and month, the tenant's
   enabled budgets and, for an API-key principal, that key's enabled budgets;
6. creates and locks each counter row in canonical order, checks headroom on each, and refuses with
   `budget_exceeded` (SQLSTATE `NXB01`, HTTP 429) or `budget_frozen` (`NXB02`, HTTP 503);
7. reserves on all of them and stamps the intent with the version, windows, effective
   `max_tokens`, reserved amount, counter keys and expiry.

The application supplies only identifiers, the principal, the deployment, the requested
`max_tokens` and `stream`; it can't supply keys or amounts. **The provider is called only after this
transaction commits**, with the `max_tokens_effective` the insert returns. No Redis is involved in
admission or accounting.

Settlement inserts one `llm_attempt_outcomes` row. `nexus_llm_settle()` locks the intent's counters
and then the intent (R3: the clock is read only after that lock), applies the time rules (a provider
result only until `expires_at`; recovery only after it, at the reserved amount), computes the cost
and adjusts every counter by `cost − reserved`. One outcome per attempt (primary key).

### 2. Schema (migration 0011)
| Table | Purpose |
|---|---|
| `catalog_versions`, `catalog_deployments`, `catalog_active` | Immutable catalog versions; one active row. Loaded and activated only by the migration role. |
| `platform_budget_versions`, `platform_budget_active` | Immutable platform ceilings (daily and monthly, both mandatory); one active row. |
| `budgets` | Tenant and API-key budgets (day or month), tighten-only, managed by tenants. |
| `budget_counters` | The authoritative totals, one row per scope and window. Written only by definer code. |
| `llm_attempts` | The intent (immutable). Trigger-set columns aren't insertable by anyone. |
| `llm_attempt_outcomes` | At most one outcome per attempt (immutable). The cost is computed by the database. |
| `llm_attempt_due` | Expiry registry for the reconciler. |

Counter keys: `p:d:YYYY-MM-DD`, `p:m:YYYY-MM`, `t:<tenant>:<budget>:<window>`,
`k:<tenant>:<api_key>:<budget>:<window>`. Lock ranks: API-key counters 1, tenant counters 2,
platform month 3, platform day 4 (platform rows last, so the hottest rows are held shortest).

### 3. Money: integer arithmetic only
- Counters and costs are **integer nano-USD** (`*_units`, `bigint`). Prices are **integer pico-USD
  per token**; 1,000 pUSD = 1 nUSD. Bounds: tokens ≤ 10⁷ per category, prices ≤ 10⁹ pUSD
  ($1,000 per million), totals ≤ 4 × 10¹⁸.
- Cost (provider-reported usage), rounded up once per attempt:
  `(in × p_in + cached × p_cached + out × p_out + 999) / 1000`.
- Reservation (hard mode, D3):
  `(max(cw × p_in, (cw − o) × p_in + o × p_out) + 999) / 1000`, where `cw` is the context window
  and `o` the effective `max_tokens`. Cached reads are never priced above plain input (CHECK).
- `reserved_maximum` settlement: **`cost_units = reserved_units`**; token columns are all NULL
  (unknown). Partial counts never price an attempt. `not_sent` and `provider_rejected`: cost 0, all
  token columns 0. `provider_reported`: all token columns present.

### 4. Global lock order L1–L9 (transaction-level locks only)
L1 F (742001, 0) → L2 T(tenant) (742002, hashtext(tenant)) → L3 activation rows → L4 budgets rows →
L5 counters by (lock_rank, counter_key), creation counting as acquisition → L6 intent → L7 outcome →
L8 due row → L9 audit.
- R1 every path acquires in increasing order; R2 no shared-to-exclusive upgrade;
- R3 one attempt per settlement or expiry transaction;
- R4 a transaction holding an M1 identity-row `FOR UPDATE` lock acquires nothing from L1–L8;
- R5 M2 never takes `FOR UPDATE` on identity rows (only FK `KEY SHARE`); counters reference only
  `budgets`;
- R6 lock timeouts 2 s (admission, settlement) and 5 s (mutation, activation, freeze).

Budget mutations take T exclusive in a `BEFORE … FOR EACH STATEMENT` trigger, so the database (not
service code) enforces L2 before L4. Catalog and platform activations take F exclusive the same
way.

### 5. Roles and privileges (D2)
- `nexus_ledger` (NOLOGIN) owns the eight SECURITY DEFINER functions and is the only role that can
  write `budget_counters`. `nexus_owner` may `SET ROLE` to it (to assign and drop the functions)
  but never inherits it. Runtime roles hold **no** write privilege on counters.
- `pg_trigger_depth()` is **not** used for authorization anywhere (a catalog test enforces this).
- Definers: fixed `search_path = pg_catalog, public, pg_temp`, schema-qualified names, no dynamic
  SQL, EXECUTE only where listed (`nexus_freeze_counter` → `nexus_recon`;
  `nexus_unfreeze_counter` → `nexus_owner`). Trigger functions verify their trigger context.
- Role rules for outcomes live in `TO <role>` RLS policies (evaluated as the caller), never in
  `current_user` inside definer code (which is the owner).
- `nexus_recon` (the reconciler) is a **trusted cross-tenant service**: column-limited reads of the
  ledger, expiry outcomes (after expiry, at the reserved amount), due-row leases, the freeze
  function and allowlisted audit events.

The exact privilege matrix is asserted by `tests/integration/test_gateway_db_security.py` (S-2).

### 6. Invariant check and freeze (D6)
The reconciler compares counters with the ledger in a REPEATABLE READ snapshot. A mismatch only
nominates a counter. `nexus_freeze_counter(key)` then re-validates under locks (F, T, the counter
row `FOR UPDATE`): while that lock is held no admission or settlement can touch the counter, so the
recomputation sees a stable state. It freezes only if its own recomputation disagrees, writes
`gateway.budget_invariant_violation` in the same transaction, and otherwise writes
`gateway.budget_invariant_unconfirmed`. Unfreezing needs migration credentials.

### 7. Audit isolation and the reconciler trust boundary
M1's `audit_log_insert` policy has no `TO` clause, so it applies to every role; permissive policies
are OR-ed and can't narrow it. Migration 0011 therefore gives `nexus_recon` and `nexus_ledger` one
permissive `WITH CHECK (true)` policy and puts every constraint in **restrictive** policies: an
action allowlist, an actor type, and `nexus_gateway_audit_scope_ok()`, which requires the row's
tenant to equal the context tenant and the named resource to exist and belong to that tenant (or a
real platform counter with no tenant context). M1 policies are unchanged.

`nexus_ctx_tenant()` parses `app.tenant_id`; **it does not authenticate tenant identity.** The
reconciler can switch its context to another real tenant and write allowlisted events for that
tenant's real resources (test TA-17 asserts this acceptance). Cross-tenant rows and fabricated
resources are refused. Residual risk: compromised reconciler credentials can write misleading but
structurally valid allowlisted events; they can't update or delete audit rows, change counter
totals, freeze a consistent counter, or record an outcome before expiry.

## Consequences
**Guarantees** (proven by the transaction structure, tested): an attempt is admitted only if, for
every derived counter, settled costs plus open reservations plus its own reservation stay within
the limit; reservations are atomic across all counters; settlement happens once per attempt;
counters equal the ledger.

**Not guaranteed:** that a counter stays at or below its limit at every commit. If a provider bills
beyond the reservation because an assumption below was violated, settlement records the true cost
(an overrun, audited as `gateway.budget_overrun`, never clamped) and later admissions are refused.

**Assumptions for the hard bound** (provider and application behaviour, documented, not verifiable
offline): A1 billed input + output ≤ the catalog context window; A2 billed output (including
reasoning) ≤ the `max_tokens` sent; A3 catalog prices equal effective prices; A4 no billable
category beyond input, cached-input read and output for allowlisted requests; A5 the gateway
enforces the request allowlist and sends the recorded deployment and `max_tokens_effective`; A6 the
provider is called only after the intent commits; A7 provider-side retries aren't billed separately;
A8 whole-token billing.

**Limitations:** L1 no unconditional spending guarantee; L2 hard-mode reservations reduce how many
requests fit at once; L3 a stale catalog price makes the ledger wrong until loaded; L4 no provider
invoice reconciliation in M2; L5 missing usage is charged at the reserved amount; L6 usage counts
are application-reported (a compromised runtime holds provider keys anyway); L7 provider pricing
facts must be checked when each catalog is loaded.

**Capacity:** every attempt locks the platform day and month rows until commit. Acceptance targets
(D9, not achieved performance): 50 committed admissions/s, admission p99 ≤ 200 ms, 0 deadlocks,
0 invariant violations, no pool exhaustion at 75/s, on a Linux host with 4 vCPU, 16 GB RAM and
NVMe storage. Measured at the step 3 go/no-go.

**Operations:** re-run `deploy/postgres/bootstrap.sql` before migrating past 0010 (0011's preflight
refuses otherwise). Downgrading 0011 → 0010 drops the gateway tables and their data.

## Alternatives considered
- **A. Redis-authoritative admission:** no database enforcement of the budget set or amount;
  unbounded exposure under systematic faults. Rejected.
- **B2. PostgreSQL plus a Redis projection:** adds a second state store without changing admission.
  Rejected (no benefit for M2).
- **`pg_trigger_depth()`-gated counter writes:** an RLS expression, not a privilege; true inside any
  trigger. Rejected in favour of definer functions and zero runtime write privilege.
