# ADR-0035: Per-route deadlines and per-workspace quality-route admission (task G2.13)

- **Status:** Accepted (task G2.13).
- **Date:** 2026-11-26
- **Builds on:** ADR-0024 (gateway, the 60 s deadline), ADR-0034 (quality tier), the M1 Redis rate
  limiter (`core/security/rate_limit.py`) and tenant-task locks (`tasks/tenancy.py`).

## Context
- **One deadline for every model.** The gateway had a single deadline for all routes (60 s), but
  the models differ about 4× in latency. G2.11/G2.13 measured, at concurrency 2:
  - `qwen3:14b`: p95 36–44 s;
  - `llama3.2:3b`: p95 about 8.5 s.
- **One shared server.** All workspaces share one Ollama server that serves one request at a time
  (`OLLAMA_NUM_PARALLEL=1`). One workspace issuing many quality requests would queue everyone
  else's.
- **Existing limits were per process.** The only concurrency control was a per-process semaphore
  (`llm_max_concurrent_requests`). There was no per-workspace limit and no request quota.
- **Redis is already a hard dependency of the API.** It is used fail-closed for authentication
  rate limiting, so it is reused here. No new infrastructure.

## Decision
1. **Per-route deadline.**
   - An optional `timeout_seconds` (1–600) per route in the routes file. Without it the global
     `NEXUS_LLM_REQUEST_TIMEOUT_SECONDS` (default 60) applies, so existing routes are unchanged.
   - The deadline covers the whole request, including the single permitted "not sent" retry.
   - Providers enforce it: Ollama wraps the HTTP call in `asyncio.timeout`. The gateway adds a
     backstop: `asyncio.timeout(deadline + 1 s)` around every provider call, so a provider that
     ignores its deadline is cancelled anyway.
   - **Verified live:** cancelling the HTTP call makes Ollama cancel the generation (`srv stop:
     cancel task`, CPU back to 0% within 1 s).
   - A timeout is a 504 `provider_timeout` with a fixed body. It is recorded as a failed usage
     event and never retried.
2. **Quality admission** (`modules/gateway/quality_limits.py`): one Redis Lua script checks and
   updates both limits atomically.
   - **Concurrency per workspace.** At most `NEXUS_LLM_QUALITY_MAX_CONCURRENT_PER_WORKSPACE`
     quality requests in flight (default 1, which matches Ollama's single slot). A permit is a
     lease in a per-workspace sorted set, scored by Redis' clock at the route's deadline + 30 s.
     It is released in a `finally` (success, error, timeout or cancellation), shielded from a
     second cancellation. If a process dies, the lease expires. Expired leases are purged before
     every admission. Excess requests get **429 `quality_concurrency_limited`**,
     `Retry-After: 2`, immediately, with no queueing.
   - **Daily quota per workspace.** `NEXUS_LLM_QUALITY_REQUESTS_PER_DAY_PER_WORKSPACE` (default
     200; `0` disables it) counts **admitted** quality requests per UTC day, with a fixed window
     and keys that expire after 2 days. Beyond it: **429 `quality_quota_exceeded`**, with
     `Retry-After` set to the seconds until the next UTC midnight. A request refused for
     concurrency, or not opted in, consumes nothing.
   - **Why a quota as well as concurrency.** Concurrency bounds parallel load but not total use:
     one workspace sending requests back to back could still occupy the shared server all day.
     The quota is that abuse ceiling. It is not billing, and nothing is charged.
   - **Order.** Route lookup, then the temperature check, the external opt-in and the quality
     opt-in, then provider configured, process saturation, admission, and only then the provider.
     Authorization and opt-in failures never touch Redis.
   - **Fail closed.** If Redis is unreachable, quality requests get 503
     `quality_limiter_unavailable`. Standard routes never use the limiter.
3. **Scope of the guarantee.**
   - Correct across processes and API replicas **that share one Redis**, which is the supported
     Compose topology: the script is atomic (40 simultaneous acquisitions against a limit of 3
     admitted exactly 3), and two clients on the same Redis share the allowance (tested).
   - **Not** guaranteed with several independent Redis instances, or with Redis Cluster
     (untested, since both keys are per workspace but not hash-tagged).
   - A Redis restart without persistence loses in-flight leases (the limit is briefly
     under-enforced) and today's counters (the quota resets early). This fails open on capacity,
     not on authorization.

## Consequences
- Each model gets a realistic deadline: `qwen3:14b` 120 s in the example, while Llama keeps 60 s.
  A slow model no longer forces raising everyone's deadline, and timed-out work stops on the
  Ollama side.
- One workspace can neither occupy the quality model's only slot more than its allowance, nor use
  it all day. Standard Llama traffic is not limited, counted or slowed by any of this.
- **Remaining limits:**
  - fixed-window quota (a burst is possible at the UTC day boundary);
  - limits are deployment-wide settings, not per workspace;
  - no queueing (clients retry on 429);
  - the per-process semaphore still applies to all routes.
