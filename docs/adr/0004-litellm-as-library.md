# ADR-0004: LiteLLM embedded as a library inside the gateway module

- **Status:** Superseded by ADR-0024 (the gateway calls providers through a small `httpx`
  adapter; LiteLLM is not a dependency)
- **Date:** 2026-11-21

## Context
All LLM traffic (OpenAI primary, Anthropic secondary, Ollama for dev only) must pass through one
gateway that enforces tenant budgets, RBAC, guardrails, routing and fallback, caching, and cost
accounting in our own ledger.

## Decision
Use LiteLLM **as a Python library** behind a `ProviderAdapter` protocol in `nexus.modules.gateway`.
Callers reference model aliases (`chat-default`, `chat-fast`, `embed-default`), never provider model
names.

## Consequences
- Tenant-aware policy lives in our code, with direct access to our database and Redis.
- One service fewer to run. Provider normalization (streaming, tool calls, token usage) comes from
  LiteLLM.
- We own the routing, fallback and circuit-breaker logic, which is the core engineering showcase.

## Alternatives considered
- **LiteLLM Proxy server:** another service, and its auth, budget and tenant model would duplicate
  or conflict with ours.
- **Direct provider SDKs:** rejected (N integrations, no normalization).
