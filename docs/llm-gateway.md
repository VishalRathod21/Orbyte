# LLM gateway: operator and API guide (task G1)

One non-streaming chat endpoint. Design and reasons: [ADR-0024](adr/0024-non-streaming-gateway-httpx-adapter.md).

## What it does

```
client → POST /v1/llm/chat → authentication and gateway:use → model alias
       → privacy check (workspace opt-in for external providers)
       → one provider (Groq, Gemini or the offline fake) → usage event → response
```

Local inference through Ollama is available since G2.7 (provider `ollama`, ADR-0030).
Since Phase 2 ([ADR-0041](adr/0041-gateway-fallback-breaker-costs-and-quota.md)): declared prices
and costs per attempt, explicit per-route fallback, a circuit breaker per provider, an optional
daily request quota per workspace, a provider health view and a usage report.
Not included yet: streaming, money budgets with admission (the 0011 ledger stays unused),
embeddings through the gateway, tools and structured output.

## Fallback, circuit breaker and quota (Phase 2)

- **Fallback is opt-in per route** (`fallback = "<alias>"` in the routes file). It is tried once
  when the route's provider is unreachable, answers 5xx, or its circuit is open; never after a
  rejected request (4xx), an authentication failure, a rate limit or a timeout. The routes file
  is refused at startup if a local route names an external fallback, or a standard route a
  quality one. The response says what happened: `model` is the route that answered and
  `fallback_from` the one that failed; the usage ledger has both attempts.
- **Circuit breaker:** after `NEXUS_LLM_CIRCUIT_FAILURE_THRESHOLD` (5) consecutive outages of a
  provider, requests to it are refused for `NEXUS_LLM_CIRCUIT_COOLDOWN_SECONDS` (30) with 503
  `provider_circuit_open` and `Retry-After`, then one probe is let through. Per API process.
- **Workspace quota:** `NEXUS_LLM_REQUESTS_PER_DAY_PER_WORKSPACE` (0 = off) limits model requests
  per workspace per UTC day across all routes: 429 `workspace_quota_exceeded` until midnight.
  Fails closed (503 `quota_unavailable`) when set and Redis is unreachable. Quality routes keep
  their own limits as well.
- **Prices and costs:** `input_price_microusd_per_mtok` and `output_price_microusd_per_mtok`
  (whole micro-US-dollars per million tokens; 50000 = $0.05). Each attempt records
  `cost_nanousd` from provider-reported tokens; unknown (null) when the provider reports no usage
  or the route declares no prices. Nexus cannot verify your prices.
- **Health:** `GET /v1/llm/providers` (owners, admins, developers): configured, routes, breaker
  state; the local Ollama server is probed, external providers never are.
- **Usage:** `GET /v1/llm/usage?days=7` (owners and admins, user sessions): the workspace's own
  attempts, outcomes, fallbacks, tokens and costs by UTC day, model and actor type (max 92 days).

## Set-up

1. **Model routes file.** Copy [`deploy/llm/models.example.toml`](../deploy/llm/models.example.toml)
   to a location outside the repository. Replace each placeholder with a model id shown in your own
   provider account and set `verified_on` to the day you checked it. The loader refuses
   placeholders, unknown keys and duplicate aliases, and a bad file stops the API at startup.
2. **Environment.**

   | Variable | Purpose |
   |---|---|
   | `NEXUS_LLM_MODELS_FILE` | Path to the routes file. Unset = no models. |
   | `NEXUS_LLM_GROQ_API_KEY` | Groq key. Unset = Groq routes answer 503. |
   | `NEXUS_LLM_GEMINI_API_KEY` | Gemini key. Unset = Gemini routes answer 503. |

   Keys are read only from these variables. They are never stored in the database, returned by
   the API or written to logs. All settings are in [configuration.md](configuration.md).

   There is no setting for a provider's address. Each provider is called only at its fixed
   official HTTPS endpoint, which is a constant in the code:

   | Provider | Endpoint |
   |---|---|
   | `groq` | `https://api.groq.com/openai/v1/chat/completions` |
   | `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` |

   No environment variable, routes-file key, workspace setting or request field can change it.
3. **Run the API on the host** (`uv run nexus api` from `backend/`). The Compose stack does not
   pass these variables to the `api` container yet; that is a separate, unapproved change.
4. **Opt the workspace in** (only for external providers), as an owner or admin with a user
   session:

   ```bash
   curl -X PATCH "$NEXUS/v1/tenant" -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"settings": {"external_inference_enabled": true}}'
   ```

   `settings` replaces the whole object: include your other settings in the same call. Only the
   exact value `true` opts in. Remove the key (or set it to `false`) to return to local-only; the
   next request is refused.

## Cost and free tiers: what Nexus can and cannot do

- **Nexus cannot tell whether a provider account is billing-enabled, or whether a model is free.**
  It sends the model id from your routes file with the key you configured. If that key belongs
  to an account or project with billing enabled, or the model is a paid one, the provider
  charges you as usual. Nothing in Nexus prevents or detects that.
- **You must check this yourself, in the provider's own console, before using a real key:** the
  account or project the key belongs to, its billing configuration, and the current pricing of
  every model id in your routes file. `verified_on` records the day you did that; it is a note,
  not a guarantee.
- **Whether a free tier exists for your account, and whether it needs a payment method, is the
  provider's decision.** Google states that not every project or account is eligible for the
  Gemini API free tier. This guide makes no claim about either provider's sign-up requirements.
- **Free-tier limits can change at any time and are not guaranteed capacity.** Requests per
  minute and per day, tokens per minute and the list of available models are set by the provider
  and differ between accounts. Expect 429 responses; the gateway passes them on and does not
  retry them.
- The gateway itself never enables billing, never switches to a paid tier and never falls back to
  another provider or model.

## Privacy

- A workspace is **local-only by default**. External routes answer 403
  `external_inference_not_enabled` and nothing is sent anywhere.
- Opting in means prompt content goes to the provider named in the response's `provider` field.
- Do not send confidential, sensitive or personal data to an unpaid Gemini tier: its terms allow
  Google to use the content to improve products and to have it read by reviewers. Opting in does
  not change that.
- Usage events store metadata only: who, which alias, provider and model, token counts, status
  and latency. Never the prompt, the answer or a key.

## API

Both endpoints accept a user session (bearer token) or an API key (`X-API-Key`), and need the
`gateway:use` permission (owner, admin, developer and member roles).

### `POST /v1/llm/chat`

```json
{
  "model": "fast",
  "messages": [
    {"role": "system", "content": "You are concise."},
    {"role": "user", "content": "Explain row-level security in one sentence."}
  ],
  "max_output_tokens": 256,
  "temperature": 0.2
}
```

- `model` is an alias from the routes file, never a provider model id.
- `messages`: 1–100 messages, roles `system` (first only), `user`, `assistant`; the last one must
  be `user`. Text only.
- `max_output_tokens` is optional and clamped to the route's limit.
- `temperature` (0–2) is accepted only when the route sets `temperature = true`.
- An Ollama route may set `think = false` (or `true`) in the routes file (G2.11). It is sent to
  Ollama as its top-level `think` flag. Hybrid reasoning models such as `qwen3` need
  `think = false`: otherwise the output budget is spent on hidden reasoning and the answer comes
  back empty with `finish_reason: length` (measured). Routes without it send nothing. Returned
  reasoning text is never part of an answer and never logged.
- **Quality routes (G2.12, ADR-0034).** A route with `tier = "quality"` (for example `qwen3:14b`)
  is used only when the request names its alias **and** the workspace has opted in:

  ```bash
  curl -X PATCH "$NEXUS/v1/tenant" -H "Authorization: Bearer $TOKEN" \n    -H "Content-Type: application/json" \n    -d '{"settings": {"quality_models_enabled": true}}'   # owner/admin; replaces all settings
  curl -X POST "$NEXUS/v1/llm/chat" -H "Authorization: Bearer $TOKEN" \n    -H "Content-Type: application/json" \n    -d '{"model": "quality", "messages": [{"role": "user", "content": "…"}]}'
  ```

  - Without the opt-in the answer is 403 `quality_models_not_enabled`, and nothing is sent. The
    request is never answered by the default model instead.
  - `GET /v1/llm/models` shows each route's `tier`, and `available` follows the opt-in.
  - A quality route can't be `NEXUS_RAG_MODEL_ALIAS`: startup refuses it.
  - If the model is not pulled or fails, the usual 502 or 504 errors apply, with no fallback.
- **System path (G3.5 follow-up, [ADR-0040](adr/0040-shadow-judge-through-the-gateway.md)).**
  Tenant tasks with an approved purpose (today only the shadow judge, `task.security_screening`)
  call a model through `GatewayService.system_chat`. It accepts **local, standard-tier routes
  only** and refuses everything else before anything is sent, whatever the workspace has opted
  into. Limits, deadline and the usage record are the same as for `chat`; the usage row has
  `actor_type = task`, no user, and the purpose (migration 0020). There is no HTTP route for it.
- **Evidence chaining (G3.5 follow-up).** `evidence_chaining = true` on a route declares that
  its model reliably follows instructions combining several sources. Document answers
  ([rag.md](rag.md)) then use the longer `chained` prompt profile for that route; every other
  route keeps the `standard` one. It is a statement about the model's ability, set by the
  operator after measuring it: on the project's sets it helped `qwen3:14b` and hurt
  `llama3.2:3b`. It changes nothing for `POST /v1/llm/chat`.
- **Per-route deadline (G2.13, ADR-0035).** `timeout_seconds = 120` on a route gives it its
  own total deadline (1–600 s); other routes keep `NEXUS_LLM_REQUEST_TIMEOUT_SECONDS`. A
  timeout answers 504 `provider_timeout` with a fixed body, and the provider call is
  cancelled (Ollama then stops generating).
- **Quality-route limits (G2.13).** Per workspace, across all API processes sharing the
  deployment's Redis:
  - at most `NEXUS_LLM_QUALITY_MAX_CONCURRENT_PER_WORKSPACE` requests in flight (default 1);
    beyond it: 429 `quality_concurrency_limited`, `Retry-After: 2`;
  - at most `NEXUS_LLM_QUALITY_REQUESTS_PER_DAY_PER_WORKSPACE` admitted requests per UTC day
    (default 200, `0` = none); beyond it: 429 `quality_quota_exceeded`, with `Retry-After`
    set to the next UTC midnight;
  - if Redis is unreachable: 503 `quality_limiter_unavailable`.

  Standard routes are never limited by these. Details: [operations.md](operations.md).
- Any other field is refused with 422 (`stream`, `tools`, `n`, a provider name, and so on).

```json
{
  "id": "0193a5c2-…",
  "request_id": "5f0c…",
  "model": "fast",
  "provider": "groq",
  "provider_model": "<id from your routes file>",
  "output": {"role": "assistant", "content": "…"},
  "finish_reason": "stop",
  "usage": {"input_tokens": 31, "output_tokens": 22, "total_tokens": 53, "source": "provider_reported"},
  "latency_ms": 412
}
```

`id` is the usage event's id. `finish_reason` is `stop`, `length`, `content_filter` or `other`.
`usage.source` is `unavailable` (with null counts) when the provider did not report both token
counts; counts are never estimated.

Errors use `application/problem+json` with a stable `code`:

| Status | `code` | Meaning |
|---|---|---|
| 401 / 403 | – | Not authenticated, or no `gateway:use` (audited) |
| 403 | `external_inference_not_enabled` | Local-only workspace, external route. Nothing was sent. |
| 404 | `model_not_found` | Unknown alias |
| 422 | – / `temperature_not_supported` | Invalid request, or temperature on a route that refuses it |
| 429 | `provider_rate_limited` | Provider answered 429. Not retried. `Retry-After` is relayed in whole seconds when the provider sent a standard value (a number of seconds or an HTTP date) of at most 31 days. It is never shortened; anything else is omitted. |
| 500 | `usage_recording_failed` | The provider answered but the usage event could not be written. The answer is withheld and the request is not repeated. |
| 502 | `provider_unreachable` | No connection could be made (after the one permitted retry) |
| 502 | `provider_error` | Provider 4xx/5xx, a dropped connection or an unusable answer. Not retried. |
| 503 | `provider_not_configured` | The route's provider has no key |
| 503 | `gateway_saturated` | Too many requests in progress (`Retry-After: 1`) |
| 504 | `provider_timeout` | No answer within the deadline. Not retried. |

Provider error text is never included in a response.

### `GET /v1/llm/models`

```json
{"items": [
  {"model": "fast", "provider": "groq", "provider_model": "…", "external": true,
   "max_output_tokens": 1024, "temperature": true, "available": false}
]}
```

`available` is false when the provider has no key, or the route is external and the workspace has
not opted in.

## Retries and deadline

- One total deadline per request: 60 s by default (`NEXUS_LLM_REQUEST_TIMEOUT_SECONDS`).
- At most one retry, only when no connection to the provider could be established. Timeouts,
  dropped connections, 5xx and 429 are never retried, because the provider may already have run
  the request.

## Usage events

Table `llm_usage_events` (migration 0012), one row per attempt, append-only, tenant-isolated by
forced row-level security. `status` is `succeeded`, `failed` or `not_sent`; `error_class` is one of
`not_sent`, `provider_timeout`, `transport_error`, `provider_rate_limited`, `provider_auth_failed`,
`provider_rejected`, `provider_unavailable`, `invalid_status`, `malformed_response`,
`internal_error`. `invalid_status` means the provider sent a status code outside 100–599; the
number is not recorded and `http_status` is empty. If a usage write fails after a provider
*failure*, the provider's error is still returned and `llm_usage_record_failed` is logged; that
attempt then has no row. Since Phase 2: `error_class` can also be `circuit_open` (refused while
the provider's breaker was open; `not_sent`), rows carry `cost_nanousd` and, for a fallback
attempt, `fallback_from` (migration 0021). Read them aggregated through `GET /v1/llm/usage`.

`provider_auth_failed` means the key or project is wrong: fix the key and restart.
`provider_rejected` usually means a wrong model id or an output-cap field the provider does not
accept (see `output_cap_param` in the routes file).

## Testing

- **Offline (CI):** `uv run pytest tests/unit/test_llm_*.py tests/unit/test_config_llm.py
  tests/integration/test_llm_chat_api.py`. The fake provider and a mocked HTTP transport; no
  account, key or network.
- **Live smoke test (opt-in, never in CI):** see the docstring of
  `backend/tests/live/test_llm_live_smoke.py`. Skipped unless you set `NEXUS_LIVE_LLM_SMOKE=1`, a
  key and a model id. It calls only the fixed provider endpoints and sends at most two synthetic
  prompts per configured provider:
  - a connectivity request (endpoint, key, model id, response shape). Passing it says nothing
    about the output cap;
  - a small-cap request asking for a long answer. Only `finish_reason = length` counts as
    evidence that the cap field was applied; a long complete answer fails the test, and a short
    complete answer is reported as inconclusive, not as a pass.

  Token usage is printed as the provider reported it, or as "not reported"; it is never
  estimated. Check your account's billing configuration and the model's pricing before running it.

## Known limits

- No quota governor: a busy client can exhaust a free tier and receive 429s.
- The Compose stack is not wired for the gateway variables.
- A usage row is written after the provider answers; a crash in between loses it.
- Gemini's OpenAI-compatible endpoint is beta and partly undocumented (output-cap field, response
  example, `Retry-After`). Run the live smoke test in your account before relying on it.
