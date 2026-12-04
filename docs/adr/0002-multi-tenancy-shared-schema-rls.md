# ADR-0002: Multi-tenancy — shared schema + PostgreSQL Row-Level Security

- **Status:** Accepted; refined by ADR-0011 (context enforcement, NULL-returning helpers, pre-auth lookups). Implemented in M1.
- **Date:** 2026-11-21

## Context
Cross-tenant data leakage is the highest-impact risk for a multi-tenant AI platform: retrieved
documents end up in prompts, so a single missing `WHERE tenant_id = ...` can leak one customer's
data to another through an LLM answer.

## Decision
- Shared database and shared schema; every tenant-owned table has `tenant_id uuid NOT NULL`.
- PostgreSQL RLS is enabled and **forced** on every tenant table. Policies compare `tenant_id` to
  `current_setting('app.tenant_id')`, which is set per transaction with `SET LOCAL`.
- The runtime role `nexus_app` is not the table owner, not a superuser, and `NOBYPASSRLS`
  (created in M0 by `deploy/postgres/bootstrap.sql`, see ADR-0009). An unset tenant context makes
  queries fail closed.
- Application code also filters by tenant (defense in depth, and it lets the planner use composite
  indexes). The tenant always comes from the authenticated token, never from a client header.

## Consequences
- Isolation holds even if application code has a bug.
- Every request and task must open a transaction and set the tenant context; M1 adds a session
  helper and a `@tenant_task` decorator.
- A dedicated tenant-isolation test suite becomes a blocking CI gate.

## Alternatives considered
- **Schema-per-tenant / database-per-tenant:** stronger isolation but costly migrations and
  connection pooling at scale. Reserved for a possible dedicated enterprise tier.
- **Application-level filtering only:** rejected (one bug leaks data).
