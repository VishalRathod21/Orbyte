# ADR-0029: Answer evaluation harness, ONNX Runtime telemetry, base image (task G2.6)

- **Status:** Accepted (task G2.6). Decision 3 (base image) superseded by ADR-0051.
- **Date:** 2026-11-25
- **Builds on:** ADR-0026, ADR-0027, ADR-0028.

## Context
G2.6 was to validate real answer quality and laptop resources. No local LLM or runtime exists in
this environment, external inference is not authorized, and this machine is not the laptop. The
deployment review also found an unintended outbound connection.

## Decision
1. **Answer evaluation is deterministic and model-agnostic.**
   - Expectations per question live in `evals/datasets/rag_answers_v1.json`; the scorer is
     string/regex based, with no LLM judge.
   - The runner drives the production answer path through a gateway alias.
   - An `oracle` mode replays reference answers to self-test the harness; its results are never
     reported as model quality.
   - External routes need `NEXUS_RAG_ANSWER_EVAL_ALLOW_EXTERNAL=1` (explicit authorization).
   - `NEXUS_RAG_TEMPERATURE` (optional) sends a temperature only to routes that accept one;
     evaluations use 0. `PROMPT_VERSION` (`rag-prompt-v1`) is recorded with every result.
2. **ONNX Runtime telemetry is disabled everywhere.**
   - ONNX Runtime 1.32 contacted Microsoft's telemetry collector from a container (observed TLS
     connections).
   - `ORT_DISABLE_TELEMETRY=1` is set in the image and as a process default when `nexus` is
     imported, before ONNX Runtime can load (an explicit environment value wins).
     `onnxruntime.disable_telemetry_events()` also runs before a model loads.
   - Re-verified: no connection attempts.
3. **The base image stays `python:3.12-slim-bookworm`.**
   - Its remaining findings have no Debian fix, and the newest bookworm image has the same ones.
   - Debian 13 (`trixie`) removes both critical findings and about half of the others, and an image
     built on it passed the full smoke test.
   - As a major OS change it is recommended as a separate, CI-verified change rather than switched
     here.
4. **A local model needs a gateway adapter first.**
   - The gateway's fixed-endpoint provider set (ADR-0024) has no local provider.
   - Adding one, for example an OpenAI-compatible `ollama` provider at a fixed internal address on
     a no-egress network, is left to an explicit decision.

## Consequences
- Real LLM answer quality and laptop resources remain unvalidated. The harness
  (`test_rag_answer_eval.py`) and the measurement script (`scripts/measure_rag_resources.py`) are
  ready for when a model is authorized or the laptop is available.
- Containers built from the earlier images (`g24`, `g25`) do not carry the telemetry default.
  Rebuild before use.
