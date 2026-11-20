# ADR-0001: Modular monolith with enforced module boundaries

- **Status:** Accepted
- **Date:** 2026-11-21

## Context
Nexus AI spans identity, knowledge/RAG, an LLM gateway, agents, tools, guardrails, evals and audit.
A microservice per area would multiply deployment, networking, observability and data-consistency
work long before there is load or team structure to justify it. A naive monolith, however, tends to
decay into a tangle that can never be split.

## Decision
- One backend codebase and one image, run as separate processes (`api`, `worker`, `beat`,
  `migrate`).
- Code is organized in layers: entrypoints (`nexus.cli`, `nexus.main`, `nexus.worker`) →
  adapters (`nexus.api`, `nexus.tasks`) → bounded-context modules (`nexus.modules.*`) → shared
  kernel (`nexus.core`).
- Each module owns its tables and exposes a public `service.py`; other modules never import its
  models or repositories.
- Boundaries are enforced mechanically with **import-linter** in pre-commit and CI:
  - a `layers` contract (lower layers cannot import higher ones);
  - a `forbidden` contract keeping `nexus.core` free of FastAPI/Starlette/Celery;
  - an `independence` contract between modules, added in M1 when the first modules exist.

## Consequences
- One deploy unit, in-process calls, and a single database transaction where needed.
- A module can later be extracted into a service by turning its `service.py` into a network
  client. This is possible because nothing else reaches into its internals.
- Discipline is enforced by tooling rather than convention, so a violating import fails CI.

## Alternatives considered
- **Microservices from day one:** rejected (operational cost, distributed transactions, no
  scaling need yet).
- **Unstructured monolith:** rejected (no path to extraction, high coupling risk).
