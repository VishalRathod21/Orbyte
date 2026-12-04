# ADR-0024: Non-streaming LLM gateway with a small `httpx` adapter (task G1)

- **Status:** Accepted (task G1). Amended by G1.1 (fixed provider endpoints, fail-closed
  external classification).
- **Date:** 2026-11-24 (UTC)
- **Supersedes:** ADR-0004 (LiteLLM as a library) for the gateway's provider calls.
- **Narrows, for this path:** ADR-0019 (no streaming, fallback or circuit breaker yet) and
  ADR-0021 (credential rules kept; the LiteLLM-specific parts no longer apply).
- **Unchanged:** ADR-0020 and migration 0011 (budgets and the money ledger stay isolated and are
  not used by this path; re-plan decision D3).
- ADR-0023 is reserved for the P0b filesystem storage adapter.

## Context
The platform is being re-planned as local-first and zero-cost (decisions D1–D8): Gemini and Groq
free tiers, a Fake provider, later Ollama. Nothing in the repository could call a model: M2
delivered the database ledger and the catalog tooling only. The first product slice is one real,
non-streaming chat request through the API with usage recorded.

ADR-0004 chose LiteLLM as an embedded library. That choice was made for OpenAI and Anthropic with
streaming, fallback chains and cost tables. For this slice it does not fit:

- Groq's API is OpenAI-compatible, and Google documents an OpenAI-compatible endpoint for Gemini.
  One request shape covers both.
- LiteLLM is not installed. Adding it brings a large dependency tree and its own cost tables,
  retries and ambient-environment behaviour, which ADR-0021 already had to fence off.
- `httpx` is already locked (through `qdrant-client`), so the adapter adds no new package.

## Decision

### 1. One adapter, no LiteLLM
`nexus.modules.gateway.providers.openai_compatible.OpenAICompatibleProvider` calls
one fixed endpoint per provider with `Authorization: Bearer <key>`. **This supersedes
ADR-0004**: LiteLLM is not a dependency, and no code may import it. If a later provider needs a
different wire format, it gets its own small adapter behind the same `ChatProvider` interface.

**The destination is fixed in code (G1.1).** `PROVIDER_ENDPOINTS` in that module holds the only
two URLs the adapter can call:

- `groq`: `https://api.groq.com/openai/v1/chat/completions`
- `gemini`: `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`

There is no base-URL setting. No environment variable, routes-file key, tenant setting or request
field reaches the URL, a provider name without an entry can't be constructed, and redirects are
never followed. The first version of G1 had `NEXUS_LLM_*_BASE_URL` settings that accepted any
host (and `http://` outside staging and production); they were removed because a key and prompts
would have gone wherever the variable pointed.

**How the provider facts below were obtained.** The official pages were fetched on
**2026-11-24 (UTC)** by a delegated sub-agent, which returned an extracted report with quotations.
The table is taken from that report. The author of this ADR did not read the raw pages, and no
request has been sent to either provider. Treat every row as "the documentation said so on that
day, as reported", not as observed behaviour.

| | Groq | Gemini |
|---|---|---|
| Base URL | `https://api.groq.com/openai/v1` | `https://generativelanguage.googleapis.com/v1beta/openai` |
| Auth header | `Authorization: Bearer` (documented) | `Authorization: Bearer` (documented) |
| Output cap field | `max_completion_tokens` (documented; `max_tokens` deprecated) | **not documented** |
| `temperature` | 0–2 (documented) | ignored by newer models; "will return 400 errors in a future release" |
| Response shape and usage fields | documented | **no example on the page** |
| Error body | `{"error": {"message", "type"}}` | not documented for this endpoint |
| `retry-after` | seconds, only on 429 | **not documented** |
| Status | "mostly compatible" | "still in beta" |

Pages read by the sub-agent (final URLs, fetched 2026-11-24 UTC):

- Groq, no redirect: https://console.groq.com/docs/openai,
  https://console.groq.com/docs/api-reference#chat-create, https://console.groq.com/docs/errors,
  https://console.groq.com/docs/rate-limits
- Gemini: https://aistudio.google.com/docs/openai (reached by a 301 from
  https://ai.google.dev/gemini-api/docs/openai), https://aistudio.google.com/docs/troubleshooting
  (301 from https://ai.google.dev/gemini-api/docs/troubleshooting) and
  https://aistudio.google.com/docs/api-errors (linked from the troubleshooting page)

Verified directly, in this repository: everything about Nexus's own behaviour (tests against a
mocked transport and a real PostgreSQL). Not verified by anyone yet: any behaviour of the real
Groq or Gemini endpoints.

Because of the gaps on the Gemini side, the adapter relies on as little as possible:

- **Sent:** `model`, `messages` (roles `system`, `user`, `assistant`), one output-cap field and,
  only when the route allows it, `temperature`. Nothing else, ever.
- **The output-cap field is per route** (`output_cap_param`, default `max_completion_tokens`,
  or `max_tokens`), so an operator can match what their provider accepts without a code change.
- **`temperature` is off per route by default**; a client that sends one to such a route gets 422.
- **Parsing is strict but tolerant of absence:** `choices[0].message.content` must be text;
  token counts are recorded only when the provider reports both, otherwise usage is
  `unavailable` (never estimated).
- **Errors are classified by HTTP status only.** The provider's error text is discarded, because
  it can echo prompt content.
- **Unverified behaviour is confirmed by the opt-in live smoke test**, not assumed.

### 2. Models come from an operator file
`NEXUS_LLM_MODELS_FILE` points to a TOML file mapping an alias to one provider and that provider's
model id (`nexus.modules.gateway.model_routes`). Clients send the alias. No model id exists in the
code; the shipped example contains placeholders that the loader refuses. One alias maps to one
provider: **there is no fallback**, automatic or otherwise. The 0011 catalog is not used: it
accepts only `openai` and `anthropic` and requires non-zero prices, which is right for the paid
ledger it serves.

### 3. Privacy: local-only by default
**Every provider is external unless it is exactly the offline `fake` provider** (G1.1,
`ModelRoute.external`). The rule fails closed: a provider added later is behind the opt-in without
anyone having to list it, whatever its adapter says about itself. A workspace may use an external
route only when `tenants.settings.external_inference_enabled` is exactly the JSON value `true`.

- The setting is changed only through the existing `PATCH /v1/tenant` path: `tenant:update`,
  owner or admin, user session only (API keys can never hold that permission). The change is
  audited by the existing M1 rule (key name, not value).
- The gateway reads the setting from the database on every request, under the caller's tenant
  context. No request field can override it.
- The check runs before a provider object is touched, so a refused request makes no network call
  and writes no usage row.
- Accepting external processing does not make a provider suitable for confidential data. The
  unpaid Gemini tier's terms allow use of content to improve products and review by people.

### 4. Deadline and the single retry
One total deadline per request (`NEXUS_LLM_REQUEST_TIMEOUT_SECONDS`, default and maximum 60 s)
covers every attempt. At most **one** retry, and only when the first attempt failed before a
connection existed (`httpx.ConnectError`, `ConnectTimeout`, `PoolTimeout`): no request byte was
written, so the provider can't have processed anything. Read timeouts, dropped connections, 5xx
and 429 are never retried, because a retry could run the same inference twice. A 429 returns
429 to the client. The provider's `Retry-After` is relayed in whole seconds when it is a standard
value (delta-seconds or an IMF-fixdate) of at most 31 days; it is never shortened, and any other
value is omitted (G1.3).

### 5. Usage events (migration 0012)
`llm_usage_events`: one append-only row per attempt with tenant, principal, alias, provider,
provider model, `external`, status, error class, HTTP status, reported token counts, finish
reason, the output cap and latency. There is no column for prompt text, response text or
credentials. RLS is enabled and forced; `nexus_app` may insert only for its own context's tenant
and principal and read only its tenant's rows. No other role has any privilege.

### 6. Credentials (ADR-0021 kept)
Keys come only from `NEXUS_LLM_GROQ_API_KEY` and `NEXUS_LLM_GEMINI_API_KEY`, are `SecretStr`, and
are passed explicitly per call. The HTTP client ignores ambient configuration (`trust_env=False`)
and never follows redirects. Because no provider SDK is loaded, bare variables such as
`GROQ_API_KEY` are never read; ADR-0021's startup refusal of bare SDK variables is therefore not
needed for this path. A provider without a key is absent (503), never called with a blank key.

### 7. Fake provider
`fake` is deterministic and offline, is not external, and is refused at startup in staging and
production. CI uses it and `httpx.MockTransport`; no test needs a provider account.

## Consequences
- One real request path exists: authentication, tenant context, privacy check, provider, usage.
- Free tiers bound real capacity. There is no quota governor yet: protection is a per-process
  concurrency cap (503 beyond it), output caps and no retry on 429.
- A usage row is written after the provider answers. A crash in between loses that row. That is
  acceptable for free usage and must be redesigned (reserve first, as 0011 does) before any paid
  provider is added.
- If recording a usage row fails after a provider *failure*, the provider's error still decides
  the response and the retry; the write failure is only logged (G1.3).
- If recording a usage row fails after a successful provider call, the request fails (500): an
  unrecorded external call is treated as worse than a lost answer.
- Gemini's compatibility layer is beta and partly undocumented; its behaviour is confirmed only by
  the live smoke test in the operator's own account.

## Alternatives considered
- **LiteLLM (ADR-0004):** broad provider coverage, but a large dependency with its own retries,
  cost tables and environment handling, for two providers that share one wire format. Rejected
  for now; superseded.
- **Provider SDKs (`groq`, `google-genai`):** two more dependencies and ambient-key behaviour.
- **Reusing the 0011 catalog:** would need a migration change (providers, zero prices) and would
  blur a money ledger with free usage. Rejected (D3).
- **Retrying 5xx and timeouts:** rejected; the request may already have been processed.
