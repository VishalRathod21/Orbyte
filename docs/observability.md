# Observability

Design: [ADR-0043](adr/0043-observability-metrics-and-trace-correlation.md). Phase 4.

## Logs
Structured JSON (structlog). Every line of an API request carries `request_id` and `trace_id`;
every line of a tenant task carries the `trace_id` of the request that published it, and the
task's name. Content (questions, answers, document text) is never logged, and fields that look
like secrets are redacted (`core/security/redaction.py`).

**Follow one question:** take the `traceparent` response header (or the `trace_id` of any log
line) and search the logs of the API and the workers for that id.

## Trace ids
- A request with a valid W3C `traceparent` header keeps its trace id; anything else gets a new one.
- Every response has a `traceparent` header.
- Tenant tasks receive the id in the Celery header `nexus_trace_id`.
- No spans are exported yet (open decision in ADR-0043).

## Metrics
`GET /metrics` on each API container (port 8000, internal network only).

| Setting | Effect |
|---|---|
| `NEXUS_METRICS_TOKEN` unset, local | open |
| `NEXUS_METRICS_TOKEN` unset, staging/production | 404 |
| `NEXUS_METRICS_TOKEN` set | `Authorization: Bearer <token>` required (401 otherwise) |

| Metric | Labels | Meaning |
|---|---|---|
| `nexus_http_requests_total` | method, route, status | Requests by route template and status class |
| `nexus_http_request_duration_seconds` | method, route | Request duration |
| `nexus_llm_attempts_total` | provider, model, actor, status, error | Provider attempts |
| `nexus_llm_attempt_duration_seconds` | provider, model | Attempt duration |
| `nexus_llm_tokens_total` | model, direction | Provider-reported tokens |
| `nexus_llm_cost_nanousd_total` | model | Known cost (declared prices only) |
| `nexus_llm_fallbacks_total` | from_model, to_model | Answers given by a fallback route |
| `nexus_llm_circuit_open` | provider | 1 while a breaker refuses requests |
| `nexus_rag_answers_total` | status, streamed | Document questions by answer status |
| `nexus_rag_passages_total` | found_by, hop | Passages shown to the model |
| `nexus_conversation_streams_active` | – | Open answer streams |
| `nexus_queue_messages_ready` | queue | Waiting messages per work queue |

No metric has a tenant, user, document or request label.

## Dashboards and alerts
`deploy/observability/`: `prometheus.yml` (scrape config; the token from
`/run/secrets/nexus_metrics_token`), `nexus-alerts.yml` (alert rules), and
`grafana-nexus-overview.json` (import into Grafana). Running Prometheus and Grafana is not part of
the Compose files in this repository.

## Redis (Milestone 2)
Redis holds coordination state, not data: task locks and leases, done markers, rate-limit
counters, and Celery results. It runs without persistence (`--save '' --appendonly no`) with
`maxmemory 256mb` and `maxmemory-policy volatile-lru`. Losing a key there can let a task run
twice (a lease) or be skipped wrongly (a done marker), so the alerts treat loss as critical.

**Source.** [oliver006/redis_exporter](https://github.com/oliver006/redis_exporter), which reads
`INFO` from the `redis` service. It is not in the Compose files (pulling its image needs the
operator's approval). Run a reviewed, pinned release on the network of `redis`, with
`REDIS_ADDR=redis://redis:6379` and the Redis password (use the exporter's password-file option
where possible). It listens on 9121; `prometheus.yml` scrapes it as job `redis` at
`redis-exporter:9121`. Nothing in Redis's own configuration changes.

**Required metrics** (namespace `redis`, the exporter's default; checked against its source):

| Metric | Type | Labels | From `INFO` | Used by |
|---|---|---|---|---|
| `redis_evicted_keys_total` | counter | instance, job | `evicted_keys` | NexusRedisKeysEvicted |
| `redis_memory_used_bytes` | gauge | instance, job | `used_memory` | NexusRedisMemoryHigh / Critical |
| `redis_memory_max_bytes` | gauge | instance, job | `maxmemory` | NexusRedisMemoryHigh / Critical |
| `redis_errors_total` | counter | `err` (error type), instance, job | `errorstat_<TYPE>` (`errorstats` section) | NexusRedisWritesRefused (`err="OOM"`) |
| `redis_uptime_in_seconds` | gauge | instance, job | `uptime_in_seconds` | NexusRedisRestarted |
| `redis_up` | gauge | instance, job | (exporter: Redis reachable) | NexusRedisDown |
| `up{job="redis"}` | Prometheus | instance, job | (scrape succeeded) | NexusRedisExporterMissing |

`redis_errors_total{err="OOM"}` appears only after the first refused write (Redis lists an error
type in `errorstats` once it has occurred). Until then the alert has nothing to evaluate, which is
correct: no write was refused.

**Alerts** (`deploy/observability/nexus-alerts.yml`, group `nexus-redis`; `page` = critical,
`warn` = warning, the file's existing scheme):

| Alert | Condition | Severity | What to do |
|---|---|---|---|
| NexusRedisKeysEvicted | any increase of `redis_evicted_keys_total` in 5 min | critical | Evictions are happening at 100% of maxmemory. Find the growth: `redis-cli --scan --pattern 'nexus:tt:*' \| wc -l` (task locks and done markers, db 0) and `INFO keyspace` (Celery results are in db 1). Search worker logs for `tenant_task_lease_lost` and for work done twice (a lease may have been evicted). Then free memory or raise the limit; do not switch the policy without review. |
| NexusRedisMemoryHigh | used/max ≥ 70% for 5 min | warning | Trend check: done markers grow with task volume over 24 h, Celery results with `NEXUS_CELERY_RESULT_EXPIRES_SECONDS`. Plan headroom before 85%. |
| NexusRedisMemoryCritical | used/max ≥ 85% for 2 min | critical | Evictions start at 100%. Same investigation as above, now; reduce what is growing (results, a runaway rate-limit key space) or raise `maxmemory` (and the container limit). |
| NexusRedisWritesRefused | any increase of `redis_errors_total{err="OOM"}` in 5 min | critical | Redis refused writes: memory is full and nothing could be evicted (keys without a TTL fill it). Tasks that hit this fail. Find the keys without a TTL (`redis-cli --scan` with `TTL`), free memory, then re-run failed work from the UI. |
| NexusRedisDown | `redis_up == 0` for 1 min | critical | Redis is unreachable: the API's rate limits and every tenant task fail or retry. Check the `redis` container (`docker compose ps redis`, its logs, memory limit and OOM kills). |
| NexusRedisExporterMissing | `up{job="redis"} == 0`, or no series, for 5 min | critical | The other Redis alerts cannot fire. Restore the exporter (container, network, password). |
| NexusRedisRestarted | `redis_uptime_in_seconds < 600` | critical (fires for 10 min) | No persistence: every lease, done marker and rate-limit counter is gone. Running tasks lose their lease and stop (`tenant_task_lease_lost`) and are retried; a redelivered task whose done marker was lost runs its idempotent body again. Check the restart cause and confirm workers recovered (queues draining, no runs stuck in `running`). |

Validation: `backend/tests/unit/test_alert_rules.py` checks the rule files' structure, unique
names, severities, balanced expressions, the thresholds above, and that every metric an
expression reads is documented here. `promtool check rules` (a Prometheus image) has not been run:
it needs the operator's approval to download.

## Health
`/healthz` (process alive) and `/readyz` (database, Redis, broker, Qdrant) are unchanged.
`GET /v1/llm/providers` shows model providers and their circuit breakers (owners, admins,
developers).
