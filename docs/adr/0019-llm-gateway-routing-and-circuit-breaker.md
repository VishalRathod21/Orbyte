# ADR-0019: LLM gateway: request contract, routing, deadlines and circuit breaker

- **Status:** Accepted (M2 contract approved 2026-11-22). Implemented in M2 steps 5–7; budgets and
  accounting are ADR-0020, credentials and offline testing ADR-0021.
- **Date:** 2026-11-22
- **Refines:** ADR-0004 (LiteLLM as a library) and plan §6.2.

## Context
The gateway is the only path from Nexus to model providers. It must enforce the tenant's budgets
before spending (ADR-0020), keep provider failures from cascading, and never let a request shape
reach a provider whose cost the admission can't bound.

## Decision

### 1. Scope of M2 (approved B3)
Text chat completions, streaming and non-streaming, over an OpenAI-compatible endpoint, with
priority-chain fallback between catalog deployments of one alias. **Deferred:** embeddings (start of
M3, with a pricing addendum), Ollama, cost/latency/weighted routing, `user` and `agent` budget
scopes, soft limits and downgrade actions, all caching (exact and semantic), and live provider smoke
tests (replaced by the offline contract suite, ADR-0021).

### 2. Request allowlist (D4)
The gateway builds every provider request from a strict schema and rejects with 422:
`n ≠ 1` or `best_of`; client-chosen service or priority tiers; provider-side tools (web search, code
execution, file search) and all tool or function calling (Q19-3); prompt-cache directives and
cache-write controls; predicted outputs; audio, image or file parts; beta headers enabling
long-context or premium modes. Region, tier and context-tier settings are pinned per catalog
deployment (`pinned_params`), never chosen by clients. The adapter sends the provider's
**total-output** cap (the parameter that bounds reasoning plus visible output).

### 3. Attempt loop
For each attempt (first try, retry or fallback), in this order:
1. an M slot (section 5); 2. in half-open, a local probe permit; 3. **PostgreSQL admission** (the
intent insert commits, ADR-0020); 4. the provider call with `max_tokens_effective`; 5. settlement.

A denied admission (429) ends the request unless an earlier attempt produced content. Every retry
and fallback is admitted separately. Deadlines (approved): 60 s per request; streams 30 s to first
token, 30 s idle gap, 300 s total; settlement runs within a 5 s accounting grace (10 s ceiling)
even after a deadline or client disconnect. Fallback is allowed only before the first content
reaches the client.

### 4. Usage classification for settlement (D5)
Default: settle at the reserved amount (`reserved_maximum`). Zero cost only when the adapter can
establish the provider never accepted the request:
- `not_sent`: Nexus never started transmitting (deadline or cancellation before dispatch, breaker
  refusal, local validation, TCP or TLS connection failure);
- `provider_rejected`: a complete provider error response whose (provider, HTTP status, provider
  error type or code) is on a per-provider allowlist, each entry citing documentation that the
  request was rejected before processing. **No universal status rule.**

Everything else (timeouts or resets after transmission began, 5xx, streams ending without usage,
unknown non-zero usage fields) is `reserved_maximum`.

### 5. Concurrency cap M and circuit breaker
- **M:** `NEXUS_GATEWAY_MAX_CONCURRENT_ATTEMPTS`, default **128**, an integer from 1 to 4096: the
  maximum concurrent provider attempts per process. A slot is held from just before admission until
  the provider call ends. No queueing: a new request gets 503 `gateway_saturated`
  (`Retry-After: 1`). Uncoordinated across processes (fleet capacity P × M). Provider calls hold no
  database connection.
- **Breaker with Redis available (approved):** per deployment in the shared Redis; opens after
  N = 5 failures in a 30 s window; 30 s cooldown; exactly one globally coordinated half-open probe
  (a Redis lease). An AUTH failure opens it immediately and logs an ERROR event.
- **Redis unavailable (local mode):** per process and per deployment, in memory, never written back
  to Redis (Redis wins on recovery), labelled `breaker_mode=local`. Fresh start (process start or
  local-mode entry): closed with an empty window. Half-open admits at most **K = 2 probe provider
  calls in total** per episode; any probe failure re-opens; the first success closes; if all K end
  neutral, it re-opens. Every probe passes PostgreSQL admission; a denied admission returns the
  permit without consuming K. Fleet-wide probes can reach P × K per cooldown (not coordinated).

### 6. Local-mode amplification bound (proven under stated assumptions)
For deployment d, process p, a Redis outage of length T, and Q_p fresh starts of p in [0, T]
(restarts plus local-mode entries), the number F_p of calls that end in a failure class or whose
outcome is never observed satisfies

```
F_p ≤ (2M + N)·Q_p + (K + N + M)·⌊T/C⌋ + (N − 1)·T/W        (W = C = 30 s)
F(d) ≤ Σ_p F_p
```

With N = 5, K = 2, M = 128: `F_p ≤ 261·Q_p + 135·⌊T/30⌋ + 4·T/30`; for example 3,041 at
T = 600 s with Q_p = 1. The bound is finite for every finite Q_p but is **not** a bound in T alone:
no existing mechanism limits restarts or Redis-reachability flaps, so Q_p stays an explicit
parameter (observable: the breaker counts fresh starts). Total calls including successes can't be
bounded by any breaker that allows recovery; concurrency is bounded by P × M.

Assumptions: at most M concurrent attempts per process; each outcome observed once by the issuing
process, and observation plus opening are atomic with respect to admission; monotonic process
clock; adversarial outcomes and durations up to 300 s; at most M calls inherited at a fresh start.

## Consequences
- No request shape whose cost the reservation can't bound reaches a provider.
- A flapping provider can cost up to about 139 counted failure-class calls per process per 30 s
  cooldown in local mode, plus up to 261 per fresh start. Accepted; the optional per-deployment
  recovery cap was declined.
- Breaker state is never presented as globally coordinated in local mode.

## Alternatives considered
- **K as closed-state concurrency (round 4):** replaced by the approved half-open definition.
- **Queueing beyond M:** hides overload and holds connections; rejected for immediate 503.
- **Status-code-only zero settlement:** not defensible across providers; rejected (D5).
