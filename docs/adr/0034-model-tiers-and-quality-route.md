# ADR-0034: Model tiers: a standard default and an opt-in quality route (task G2.12)

- **Status:** Accepted (task G2.12).
- **Date:** 2026-11-26
- **Builds on:** ADR-0024 (routes file, aliases), ADR-0030 (local Ollama provider), the G2.11
  benchmark (`docs/reports/g2.11-larger-model-research.md`).

## Context
- **What G2.11 measured** (workstation CPU). `qwen3:14b` scored 37/37 and 14/14, with no false
  claims, in both runs. `llama3.2:3b` scored 34–35/37 and 14/14. Qwen costs about 3.5–4× the
  latency (median 13–15 s) and about 14 GiB RAM, against about 5 GiB. It does not fit the 8 GB
  laptop target.
- **Decision from G2.11:** keep Llama as the default and offer Qwen opt-in.
- **What the gateway had:** every alias in the routes file was callable by any principal with
  `gateway:use` (or `documents:read` plus `chat:use` for RAG). The only gate was the external
  opt-in. A slow, memory-heavy model needs an explicit decision per workspace, and must never
  become the default by accident.

## Decision
1. **Route tier.** In the routes file: `tier = "standard"` (the default) or `tier = "quality"`.
   It is independent of the provider; an external quality route needs both opt-ins.
2. **Workspace opt-in.** A quality route is used only when:
   - the request **names its alias** (`model` in `POST /v1/llm/chat` or `POST /v1/rag/query`);
     and
   - the workspace setting `quality_models_enabled` is exactly `true`.

   The setting is changed with `PATCH /v1/tenant`. That needs `tenant:update` (owners and admins,
   user sessions only; API keys can never hold it), and is audited as `tenant.updated` with the
   key name. The setting is read on every request, so switching it off takes effect immediately.
3. **Refused, never downgraded.** Without the opt-in the gateway answers 403
   `quality_models_not_enabled` **before anything is sent**; RAG does the same. The request is
   **not** silently answered by the default model: the caller asked for a specific model.
4. **Never the default.** Startup refuses `NEXUS_RAG_MODEL_ALIAS` pointing at a quality route.
   Promoting a model to default is an explicit routes-file change (its tier to `standard`), not a
   side effect.
5. **No fallback.** If the quality model is missing (not pulled), down or slow, the request fails
   with the usual gateway errors: 502 `provider_error` or `provider_unreachable`, 504
   `provider_timeout`. Ollama's error text is never relayed, and the default model is never
   tried instead.
6. **Model-specific settings stay per route.** `think = false` is set on the Qwen route only
   (G2.11). Reasoning text that Ollama returns is never part of an answer and never logged.
7. **Deployment profiles.**
   - `deploy/compose/ollama.override.yml` keeps `mem_limit: 6g` (Llama).
   - `deploy/compose/ollama-quality.override.yml` raises it to 16g and adds a separate,
     digest-pinned pull job for `qwen3:14b`.
   - One Ollama server holds one model at a time (`OLLAMA_MAX_LOADED_MODELS=1`): switching costs
     a reload (2–7 s measured).
8. **`OLLAMA_NO_CLOUD=1`** on the serving container. Verified on the pinned 0.40.17 image:
   - the server reports "Ollama cloud disabled: true";
   - the startup calls to `ollama.com` stop;
   - local models load and answer.

   It is not set on the pull jobs, which must reach `registry.ollama.ai`; its effect on pulls was
   not verified, because that needs a download.

## Consequences
- Workspaces get the better model only by an owner's or admin's explicit, audited decision, and
  callers only by naming it. Ordinary traffic never pays Qwen's latency.
- A request for the quality model without the opt-in is a clear 403, not a quieter lower-quality
  answer.
- Deployments that never add the quality profile are unchanged (6g, Llama only). A quality route
  configured without the model pulled fails per request (502); it never falls back.
- **Not covered:**
  - per-route deadlines (the 60 s gateway deadline applies to both models);
  - per-tenant quotas for the quality route;
  - GPU inference (blocked by the CUDA/WSL issue found in G2.11);
  - laptop validation.
