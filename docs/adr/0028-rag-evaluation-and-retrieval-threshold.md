# ADR-0028: RAG evaluation and the retrieval score threshold (task G2.5)

- **Status:** Accepted (task G2.5).
- **Date:** 2026-11-25
- **Builds on:** ADR-0026 (local embeddings), ADR-0027 (grounded question answering).

## Context
G2.4 made document question answering work; G2.5 makes retrieval measurable. One open question was
`NEXUS_RAG_MIN_SCORE`: smoke tests showed unrelated chunks scoring 0.51–0.52, which tempted a
non-zero default.

## Decision
1. **A versioned, synthetic dataset** (`evals/datasets/rag_retrieval_v1.json`): two workspaces,
   all document states, seven question categories, phrase-based ground truth that does not depend
   on chunk boundaries, validated on load.
2. **Evaluation through the production path.** An opt-in integration test
   (`NEXUS_RAG_EVAL_CACHE`) ingests through the worker with the real embedder and asks through
   `POST /v1/rag/query`. Results go to `evals/results/` as JSON and Markdown. Any error, isolation
   or state violation, citation-offset mismatch, metric below its floor, or score drift fails the
   run. Metric code is unit-tested.
3. **The threshold stays at 0.** The measured distributions overlap: the weakest best-relevant
   score is 0.600 and the strongest unanswerable top score is 0.614. The lowest lossless threshold
   (about 0.55) has a 0.003 margin over a real evidence chunk, and the dataset is small and biased
   toward high scores. A threshold would trade silent evidence loss for a benefit the dataset
   cannot demonstrate. Weak evidence is left to the answer prompt's `INSUFFICIENT_EVIDENCE` rule
   and to visible citations. The criteria for revisiting are in `docs/rag-evaluation.md`.
4. **The base image's unused `pip` is removed** from the runtime image. It was the only source of
   Python-package findings in the Trivy scan.

## Consequences
- Retrieval quality has a reproducible baseline (Hit@5 1.0, Recall@5 1.0, MRR 0.944 on v1) and
  regression floors; it is not evidence of quality on real customer documents.
- Real LLM answer quality remains unvalidated until a model is authorized.
- Laptop measurements remain pending.
