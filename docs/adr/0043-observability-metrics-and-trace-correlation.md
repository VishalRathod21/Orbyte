# ADR-0043: Observability: Prometheus metrics and trace correlation without new dependencies

- **Status:** Accepted (Phase 4, observability)
- **Date:** 2026-11-28
- **Narrows:** the implementation plan §9 (OpenTelemetry tracing, Langfuse, Grafana and Tempo in an
  `observability` profile). Those need new packages and images, which need the owner's approval;
  this ADR delivers what works without them and records the rest as an open decision.

## Context
Nexus had structured JSON logs with a request id, liveness and readiness checks, and a usage
ledger in PostgreSQL. It had no metrics, no way to follow one question across the API and the
workers, and no alert or dashboard definitions. The OpenTelemetry API is present only as a
transitive dependency (no SDK, no exporter); no metrics library is installed.

## Decision
1. **Metrics** (`nexus.core.metrics`): a small, thread-safe registry of counters, gauges and
   fixed-bucket histograms that renders the Prometheus text format. One definition per metric:
   HTTP requests and latency (by route *template*), model attempts, latency, tokens, known cost
   and fallbacks, circuit-breaker state, RAG answers and how passages were found, open answer
   streams, and queue depth read from the broker when scraped.
2. **No tenant, user, document or request identifiers in labels**, and never content. Metrics are
   an operator's deployment-wide view; per-workspace usage is in `GET /v1/llm/usage`, under the
   workspace's own access control. Label sets are closed; a runaway one is capped at 2,000 series.
3. **`GET /metrics`** on each API process: not under `/v1`, not forwarded by the web server; with
   `NEXUS_METRICS_TOKEN` a bearer token is required; deployed without a token it answers 404.
4. **Trace correlation** (`nexus.core.tracing`): each request adopts a valid W3C `traceparent` or
   gets a new trace id; it is bound to every log line (`trace_id`), returned in the response's
   `traceparent`, and carried in a Celery message header to the tasks the request publishes, whose
   log lines carry it too. One search for a trace id shows a request, its model attempts and the
   tasks it caused.
5. **Operator files** (`deploy/observability/`): a Prometheus scrape configuration (token from a
   file), alert rules (5xx rate, open circuits, model failure rate, slow answers, queue backlog,
   scrape failure) and a Grafana dashboard. Not started by any Compose file here.

## Open decision (needs the owner)
- **Span export (OpenTelemetry SDK + OTLP exporter)** for timing views in Jaeger or Tempo:
  a new dependency set and a collector image. The trace ids above are already W3C, so spans would
  line up with the logs.
- **Running Prometheus and Grafana** in Compose: images to pull.
- **Langfuse** (plan §9): sends prompts and completions to a third party; not compatible with the
  local-only default without a separate privacy decision.

## Consequences
- Metrics are per process and reset on restart, as Prometheus expects.
- Workers expose no metrics endpoint; their health is visible through queue depth, ingestion
  states and logs (with trace ids). A worker metrics port would be part of the span-export
  decision.
- A scrape opens one short broker connection to read queue depths.
