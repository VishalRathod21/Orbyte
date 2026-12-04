# ADR-0030: Local LLM inference through Ollama (task G2.7)

- **Status:** Accepted (task G2.7).
- **Date:** 2026-11-25
- **Amends:** ADR-0024 (fixed provider endpoints, no base-URL settings).
- **Builds on:** ADR-0027 (grounded answers), ADR-0029 (answer evaluation).

## Context
Answers so far needed an external provider (with the workspace opt-in) or the offline fake. A
local model keeps questions and documents inside the deployment. ADR-0024 forbade URL settings so
that configuration could never redirect a key or a prompt to another host.

## Decision
1. **Provider `ollama`** (`modules/gateway/providers/ollama.py`).
   - It calls Ollama's native `POST /api/chat` with `stream: false`.
   - It maps `prompt_eval_count`/`eval_count` to usage and `done_reason` to the finish reason.
   - It uses the same transport rules as the external adapter: no proxies from the environment,
     no redirects, a size-capped body, and server text never relayed. A failure before connecting
     is "not sent" (one retry); later failures are never retried.
   - `options.num_ctx` (`NEXUS_LLM_OLLAMA_NUM_CTX`, default 8192) is always sent, because Ollama's
     default context is smaller than a grounded prompt and it truncates silently.
   - `options.num_thread` (`NEXUS_LLM_OLLAMA_NUM_THREAD`, unset by default) is sent only when it is
     set. Added in M7.2 (finding F-7): Ollama sizes its runner from the host's CPU count, not the
     container's cpuset, and a pinned server was oversubscribed (12 threads on 2 CPUs) until every
     call timed out. All callers must send the same value, or Ollama reloads the model.
   - `temperature` and a fixed `seed` are sent only when the route allows a temperature.
   - There is no API key.
2. **A local-only address: the exception to ADR-0024.**
   - `NEXUS_LLM_OLLAMA_URL` must fully match `http://(ollama|localhost|127.0.0.1|[::1])[:port]`:
     no credentials, path, query, other host or HTTPS. The path is a constant.
   - It is the only `llm_*` URL setting. External providers still have none, and a guard test
     enforces this.
   - Unset means ollama routes answer 503 `provider_not_configured`.
3. **Local, not external.**
   - `LOCAL_PROVIDERS = {fake, ollama}`. `ModelRoute.external` is true for every other name, so
     unknown providers and lookalikes such as `Ollama` or `ollama2` stay external (fail closed).
   - Ollama routes therefore work in local-only workspaces, and their usage rows record
     `external = false`. `verified_on` is optional for local routes.
4. **No fallback.** Ollama down, model missing, timeout or malformed answer ends the request with a
   gateway error (502, 504). No external provider is tried, even when one is configured and the
   workspace has opted in (integration-tested).
5. **Deployment** (`deploy/compose/ollama.override.yml`, opt-in):
   - **Runtime:** `ollama/ollama:0.40.17`, pinned by digest, only on the internal network `llm_net`
     (no route out, no host port), read-only root filesystem, all capabilities dropped,
     `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`, limit 6g.
   - **Access:** only the api joins `llm_net`.
   - **Download:** a separate one-off `ollama-model-pull` job (profile `llm-models`, default
     network) downloads the model and checks the weights blob against the pinned digest.
6. **Model:** `llama3.2:3b` from the official Ollama library.
   - Weights layer `sha256:dde5aa3f…` (2,019,377,376 bytes), Q4_K_M GGUF, 3.2B parameters,
     Ollama model id `a80c4f17acd5…`.
   - Licensed under the Llama 3.2 Community License (commercial use allowed under its terms,
     including the acceptable-use policy and the attribution requirement). A small model chosen
     for laptop-class hardware, not for production-quality answers.
7. **Prompt `rag-prompt-v3`** (ADR-0027 amended):
   - An explicit answer format, a closing reminder that states the decline rule first, and
     recognition of the `INSUFFICIENT_EVIDENCE` marker anywhere in the answer as a word.
   - An extra anti-injection sentence was tried (v4) and reverted, because it made results worse.

## Verified isolation (workstation, G2.7)
- **No outbound access.** From inside the ollama container, DNS fails ("server misbehaving"), TCP
  to public addresses times out, and `ollama pull` fails. The container is attached only to
  `llm_net` and publishes no port.
- **No host access.** The Ollama API is unreachable from the host.
- **Real path.** Inference through the api container (HTTP → api → gateway → `http://ollama:11434`)
  worked in a workspace without the external opt-in, with usage recorded as `external = false`.
- **Limits.** The evaluation used a temporary loopback relay container (127.0.0.1 only) because
  the evaluation runs the API in-process; Ollama itself kept no outbound access. Docker's internal
  networks are the enforcement point; a host firewall or another network driver is not covered
  here.

## Consequences
- Local answers are possible without external inference. Quality is measured, not assumed: see
  `docs/rag-answer-quality.md` (34/37 deterministic checks; two answers repeat an injected claim).
- Memory: the 3B model holds 2.5–4.1 GiB depending on context size and load, which is tight on 8 GB
  machines. Laptop feasibility is unmeasured.
- Requests are served one at a time; latency grows linearly with concurrency.
