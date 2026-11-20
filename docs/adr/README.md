# Architecture Decision Records

Short, immutable records of significant decisions. To change a decision, add a new ADR that
supersedes the old one (and mark the old one `Superseded by ADR-XXXX`).

| ADR | Title | Status |
|---|---|---|
| [0001](0001-modular-monolith.md) | Modular monolith with enforced module boundaries | Accepted |
| [0002](0002-multi-tenancy-shared-schema-rls.md) | Multi-tenancy: shared schema + PostgreSQL Row-Level Security | Accepted (implemented in M1) |
| [0003](0003-pgvector-colocated-vectors.md) | pgvector in PostgreSQL instead of a dedicated vector database | Accepted (used from M3) |
| [0004](0004-litellm-as-library.md) | LiteLLM embedded as a library inside the gateway module | Accepted (implemented in M2) |
| [0005](0005-langgraph-postgres-checkpointing.md) | LangGraph with PostgreSQL checkpointing for durable agents | Accepted (implemented in M5) |
| [0006](0006-celery-rabbitmq-delivery-semantics.md) | Celery on RabbitMQ: at-least-once delivery, dead-letter queues | Accepted |
| [0007](0007-object-storage-s3-abstraction-seaweedfs.md) | S3 object storage abstraction; SeaweedFS replaces MinIO for local dev | Accepted |
| [0008](0008-async-execution-in-celery.md) | Running async code in Celery tasks (AsyncRunner) | Accepted |
| [0009](0009-database-roles-and-migrations-as-job.md) | Separate database roles; migrations run as a one-off job | Accepted |
| [0010](0010-configuration-and-runtime-model.md) | Environment-based configuration, one image with four roles, compose profiles | Accepted |

Template: [template.md](template.md)
