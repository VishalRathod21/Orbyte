# Architecture Decision Records

Short, immutable records of significant decisions. To change a decision, add a new ADR that
supersedes the old one (and mark the old one `Superseded by ADR-XXXX`).

| ADR | Title | Status |
|---|---|---|
| [0001](0001-modular-monolith.md) | Modular monolith with enforced module boundaries | Accepted |
| [0002](0002-multi-tenancy-shared-schema-rls.md) | Multi-tenancy: shared schema + PostgreSQL Row-Level Security | Accepted; refined by ADR-0011 |
| [0003](0003-pgvector-colocated-vectors.md) | pgvector in PostgreSQL instead of a dedicated vector database | Superseded in part by ADR-0022 |
| [0004](0004-litellm-as-library.md) | LiteLLM embedded as a library inside the gateway module | Superseded by ADR-0024 |
| [0005](0005-langgraph-postgres-checkpointing.md) | LangGraph with PostgreSQL checkpointing for durable agents | Accepted (implemented in M5) |
| [0006](0006-celery-rabbitmq-delivery-semantics.md) | Celery on RabbitMQ: at-least-once delivery, dead-letter queues | Accepted |
| [0007](0007-object-storage-s3-abstraction-seaweedfs.md) | S3 object storage abstraction; SeaweedFS replaces MinIO for local dev | Accepted |
| [0008](0008-async-execution-in-celery.md) | Running async code in Celery tasks (AsyncRunner) | Accepted |
| [0009](0009-database-roles-and-migrations-as-job.md) | Separate database roles; migrations run as a one-off job | Accepted; amended for M2 roles |
| [0010](0010-configuration-and-runtime-model.md) | Environment-based configuration, one image with four roles, compose profiles | Accepted |
| [0011](0011-tenant-context-and-preauth-rls.md) | Tenant context enforcement and pre-authentication RLS lookups | Accepted (M1); amended for M2 definers |
| [0012](0012-tokens-sessions-csrf-api-keys.md) | Access tokens, sessions, refresh rotation, CSRF and API keys | Accepted (M1) |
| [0013](0013-audit-log-reliability.md) | Audit log reliability and append-only semantics | Accepted (M1); amended for M2 events |
| [0014](0014-authorization-policy-and-database-backstop.md) | Authorization policy with a database backstop | Accepted (M1); actorless clause superseded by ADR-0015 |
| [0015](0015-elevated-contexts-and-creator-key-revocation.md) | Elevated database contexts; API keys revoked with their creator's membership | Accepted (M1); amended for M2 reconciler |
| [0016](0016-session-revocation-is-final.md) | Auth-session revocation is final | Accepted (M1) |
| [0017](0017-invitations-management-api-and-operator-reset.md) | Invitation lifecycle backstop, management API, operator password reset | Accepted (M1) |
| [0018](0018-tenant-tasks-and-operator-cli.md) | Tenant-aware background tasks and the step 8 operator CLI | Accepted pending review (M1); amended for M2 |
| [0019](0019-llm-gateway-routing-and-circuit-breaker.md) | LLM gateway: request contract, routing, deadlines and circuit breaker | Accepted (M2) |
| [0020](0020-budgets-postgresql-authoritative-admission.md) | Budgets and accounting: PostgreSQL-authoritative admission (B1) | Accepted (M2; database layer in step 1) |
| [0021](0021-provider-credentials-and-offline-testing.md) | Provider credentials from the environment; offline testing | Accepted (M2) |
| [0022](0022-qdrant-vector-store-and-network-isolation.md) | Qdrant vector store: network isolation, split keys, hardening | Accepted (P0a) |
| [0024](0024-non-streaming-gateway-httpx-adapter.md) | Non-streaming LLM gateway: `httpx` adapter, model routes, local-only default, usage events | Accepted (G1) |
| [0025](0025-document-ingestion-and-tenant-vectors.md) | Document ingestion and tenant-isolated vectors; purpose `task.document_ingestion` | Accepted (G2.2) |
| [0026](0026-local-cpu-embeddings-fastembed.md) | Local CPU embeddings: pinned bge-small-en-v1.5 via FastEmbed, offline runtime, dedicated ingest-worker | Accepted (G2.3) |
| [0027](0027-grounded-document-question-answering.md) | Grounded document question answering: `/v1/rag/query`, untrusted-context prompt, gateway-only answers, privacy-first | Accepted (G2.4) |
| [0028](0028-rag-evaluation-and-retrieval-threshold.md) | RAG evaluation through the production path; retrieval score threshold kept at 0 | Accepted (G2.5) |
| [0029](0029-answer-evaluation-telemetry-and-base-image.md) | Deterministic answer-evaluation harness; ONNX Runtime telemetry disabled; base image decision | Accepted (G2.6); base image decision superseded by ADR-0051 |
| [0030](0030-local-ollama-provider.md) | Local LLM inference through Ollama: local-only address, no fallback, isolated `llm_net`; prompt v3 | Accepted (G2.7) |
| [0031](0031-source-screening-and-answer-validation.md) | Source screening (withheld instruction-like text, superseded marks) and answer validation; adversarial evaluation | Accepted (G2.8) |
| [0032](0032-reindex-recovery.md) | Re-index recovery from canonical PostgreSQL chunks: per-document task, workspace-wide trigger for owners/admins, index status | Accepted (G2.9) |
| [0033](0033-ingestion-screening-and-document-trust.md) | Ingestion-time screening and document trust levels (clean, flagged, approved, quarantined); quarantine excluded from retrieval; reviews by owners/admins | Accepted (G2.10) |
| [0034](0034-model-tiers-and-quality-route.md) | Model tiers: `llama3.2:3b` stays the default; `qwen3:14b` is an opt-in quality route (workspace `quality_models_enabled`, never the default, no fallback); 16g quality profile; `OLLAMA_NO_CLOUD` | Accepted (G2.12) |
| [0035](0035-route-deadlines-and-quality-admission.md) | Per-route deadlines (`timeout_seconds`, gateway cancellation backstop) and per-workspace quality-route admission: atomic Redis lease-based concurrency limit and UTC-day quota, fail closed | Accepted (G2.13) |
| [0036](0036-frontend-architecture.md) | Frontend: static React + TypeScript SPA (Vite) behind a same-origin reverse proxy; no BFF; tokens in memory, single-flight cross-tab refresh (supersedes plan §6.6 Next.js) | Accepted (G2.14) |
| [0037](0037-production-web-server.md) | Production web server (nginx, run unprivileged), TLS modes, edge security headers with a strict CSP, trusted-proxy client address, a self-contained production Compose file, Qdrant TLS | Accepted (G2.19) |
| [0038](0038-ingestion-ranges.md) | Large documents indexed in checkpointed chunk ranges on an `ingest_bulk` queue (migration 0016); configurable embedding threads | Accepted (G3.5) |
| [0039](0039-rescreening-trust-policy.md) | Re-screening under the approved trust policy: append-only screening history, only-stricter system transitions, re-review flag, judge shadow log (migration 0017) | Accepted (G3.5) |
| [0040](0040-shadow-judge-through-the-gateway.md) | The shadow judge calls a local model through the gateway as a task actor with its own reviewed purpose; usage ledger gains a task actor (migration 0020); shadow only | Accepted (G3.5 follow-up) |
| [0041](0041-gateway-fallback-breaker-costs-and-quota.md) | Gateway completion: explicit per-route fallback, per-provider circuit breaker, declared prices and costs (migration 0021), optional workspace request quota, provider health and usage endpoints | Accepted (Phase 2) |
| [0042](0042-conversations-and-streaming.md) | Saved, per-user conversations (migration 0022) with a database-enforced message order and one answer at a time; streamed answers (SSE) with cancellation on disconnect | Accepted (Phase 3) |
| [0043](0043-observability-metrics-and-trace-correlation.md) | Prometheus-format metrics (no tenant labels, token-protected `/metrics`) and W3C trace correlation across API and workers, without new dependencies; span export left open | Accepted (Phase 4) |
| [0044](0044-agent-runtime.md) | Agent runtime: bounded graph executor (no LangGraph yet), durable runs with a database-enforced lifecycle, `task.agent_run` through the gateway's system path, a dedicated agent-worker | Accepted (Phase 5) |
| [0051](0051-debian-13-base-setuid-and-scan-exceptions.md) | Debian 13 base image for the backend images, setuid and setgid cleared from named programs, a second scan that includes unfixed findings with reviewed, expiring exceptions | Accepted |
| [0050](0050-read-only-cloud-demo.md) | A read-only cloud demo as a separate hosting profile: an edge worker with the web container's contract, visitors through the invitation flow, the API behind an edge key, the schema transferred to a database without a superuser | Accepted (rehearsed locally, not deployed) |
| [0049](0049-api-compatibility-and-developer-access.md) | `/v1` additive-only compatibility, API-key route classes, generated reference with drift tests, single-file Python client | Accepted (Phase 10) |
| [0048](0048-admin-overview-and-policies.md) | Admin overview (counts only), `agents_enabled` / `tools_enabled` workspace switches, usage in Activity; retention left to the owner | Accepted (Phase 9) |
| [0047](0047-evaluation-platform.md) | Workspace evaluations: immutable datasets, runs on the agent-worker under `task.evaluation` (local models only), deterministic scoring without a model judge | Accepted (Phase 8) |
| [0046](0046-approvals-and-guardrails.md) | Human approval of side-effecting tool calls (pause, decide, resume exactly once; requester can never decide) and deterministic guardrails for secrets and payment data | Accepted (Phase 7) |
| [0045](0045-mcp-tools.md) | Tools from operator-declared MCP servers (in-house client, no SDK yet), schema-validated arguments, screened results, read-only until approvals exist (DB invariant) | Accepted (Phase 6) |

Template: [template.md](template.md)
