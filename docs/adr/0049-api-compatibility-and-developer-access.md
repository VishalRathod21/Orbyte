# ADR-0049: API compatibility rules and developer access

- **Status:** Accepted (Phase 10, API and developer platform)
- **Date:** 2026-11-28

## Context
The API grew from documents and questions to agents, tools, approvals, evaluations and admin.
Developers integrate with API keys; they need stable rules, a reference that matches the code, and
a client.

## Decision
1. **`/v1` compatibility.** Within v1: fields and endpoints may be **added**; a field is never
   removed, renamed or retyped, an error `code` is never repurposed, and an endpoint never needs a
   stronger permission than before without a new path. Clients must ignore unknown fields.
   A breaking change means `/v2`, running next to `/v1` for at least one release.
2. **Errors** are problem responses (`type`, `title`, `status`, `detail`, `code`) with
   `X-Request-ID`; rate limits add `Retry-After`. `code` is the stable contract, `detail` is text.
3. **Who may use what with an API key** is classified per route (the closeout test enforces that
   every route has a class): documents, `/v1/rag/query`, models and raw chat, workspace reads and
   provider health. Conversations, agents, tools, approvals, evaluations and admin are **user
   sessions only**: they record a person (creator, approver) and API keys have none. Opening agent
   runs to keys needs a schema change (a run's actor) and is left open.
4. **Reference and contract stay in step with the code**: `scripts/export_openapi.py` writes
   `frontend/openapi.json`, `scripts/api_reference.py` writes `docs/api/reference.md`; unit tests
   fail when either is stale.
5. **Python client** `sdk/python/nexus_client.py`: one file, httpx only, typed, for API-key use
   (documents, questions, models, chat); tested against the real API in
   `tests/integration/test_sdk.py`. Not published to a package index (that needs the owner).

## Open decisions
- API-key access to agent runs (actor model), webhooks for run completion (egress review), a
  TypeScript client, publishing the Python client.
