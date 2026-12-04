# ADR-0041: Gateway completion: explicit fallback, circuit breaker, costs and workspace quota

- **Status:** Accepted (Phase 2, gateway completion)
- **Date:** 2026-11-28
- **Amends:** ADR-0024 §"one alias, one provider" and ADR-0034 §5 ("no fallback"): fallback now
  exists, but only when the operator declares it per route; without that declaration nothing
  changes. Implements, in a reduced form, what ADR-0019 deferred (fallback, circuit breaker).
- **Unchanged:** ADR-0020 and migration 0011 stay unused (see "Not done").

## Context
The gateway had one route per alias, one retry for requests that were never sent, a global
concurrency limit and per-workspace limits for quality routes. Missing for a production gateway:
a way to keep answering when a provider is down, a way to stop hammering a provider that is down,
costs in the usage ledger, an operator view of provider health, a workspace's own usage report,
and an optional allowance for standard routes.

## Decision
1. **Route metadata** (routes file, all optional): `context_window`;
   `input_price_microusd_per_mtok` and `output_price_microusd_per_mtok` (integers, both or
   neither; local providers default to 0, external ones to unknown); `fallback`.
2. **Costs** (migration 0021): each attempt records `cost_nanousd` = provider-reported tokens ×
   declared prices, rounded half up; NULL when either is missing. Never estimated. The database
   refuses a cost on a row without reported usage. Usage reports sum known costs and count the
   rows without one next to the sum.
3. **Explicit fallback.** A route may name one fallback alias. It is tried once, after the
   primary failed with a provider outage (not sent, transport error, 5xx, invalid status, circuit
   open), never after a rejected request, an authentication failure, a rate limit or a timeout.
   Load-time rules: the target exists and is another route; **a local route never falls back to
   an external one; a standard route never falls back to a quality one**. So every opt-in that
   admitted the request also covers the target, and no runtime privacy check is needed. Fallback
   is not chained. It is visible: the response's `model` is the route that answered and
   `fallback_from` the one that failed; the ledger has rows for both, the fallback's naming the
   failed route.
4. **Circuit breaker per provider, per API process.** Consecutive provider-outage failures
   (default 5) open it for a cooldown (default 30 s); then one probe. While open, requests to that
   provider are refused at once (503 `provider_circuit_open`, `Retry-After`), recorded as
   `not_sent` with `error_class = circuit_open`, and go to the route's fallback if it has one.
   Request and account errors never trip it. In-process state: each process learns separately
   (at most `threshold` extra failures each) in exchange for no new dependency.
5. **Workspace request quota for all routes** (`NEXUS_LLM_REQUESTS_PER_DAY_PER_WORKSPACE`,
   default 0 = off). One atomic Redis counter per workspace and UTC day; 429
   `workspace_quota_exceeded` with `Retry-After` until midnight; counted per request (retry and
   fallback included in one); fails closed (503) when enabled and Redis is down; system tasks are
   not counted.
6. **Operational endpoints.** `GET /v1/llm/providers` (`observability:read`: owner, admin,
   developer; API keys of those roles): configured, routes, breaker state, and a probe of the
   local Ollama model list only. External providers are never probed. `GET /v1/llm/usage`
   (`billing:read`: owner, admin; user sessions only): the workspace's own attempts, outcomes,
   fallbacks, tokens and costs by UTC day, model and actor type, up to 92 days.

## Not done (and why)
- **Migration 0011 money ledger and PostgreSQL-authoritative budget admission (ADR-0020).**
  Designed for paid OpenAI/Anthropic deployments with mandatory prices and reservation before each
  call. The local-first re-plan (D3) set it aside; wiring it now would be an architecture change
  with its own review, not a gap fill. Costs are recorded so it can be built on them later.
- **Money budgets per workspace.** Only a request quota. A token or money budget needs admission
  before the call (reservation and settlement), which is what 0011 is for.
- **Routing strategies** (cheapest, latency-based, weighted) from the original plan: not needed
  for one or two providers per deployment.
- **A shared (Redis) breaker** across processes.
- **Streaming**: Phase 3.

## Consequences
- An operator can keep a workspace answering through a provider outage, but only to a target that
  is at least as private and no more expensive in tier than the original.
- A fallback answer comes from a different model: callers can see it (`fallback_from`) and should
  treat answer quality accordingly.
- Breaker state differs between API processes and resets on restart.
- Costs depend on the operator's declared prices being right; Nexus cannot verify them.
