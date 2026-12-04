# ADR-0047: Workspace evaluation platform with deterministic scoring

- **Status:** Accepted (Phase 8, evaluation platform)
- **Date:** 2026-11-28
- **Relation:** the repository's own evaluation harness (`tests/rag_eval`, held-out sets) stays a
  developer tool and is untouched; this ADR adds evaluation **for workspaces**, on their documents.

## Context
Workspaces need to know whether answers about their own documents are right before relying on
them, and to compare models or settings. They have no access to the repository's harness.

## Decision
1. **Datasets** (`evals:write`): 1-500 cases, each a question with deterministic expectations:
   documents that should be retrieved, phrases that must or must not appear, or a required
   decline. Datasets and cases are immutable (a changed set is a new dataset).
2. **Runs** (`evals:write` to start or cancel, `evals:read` to read): one dataset, one model alias
   (default: the deployment's answer model), **local standard-tier only**, one active run per
   workspace (serialised by an advisory lock). Executed by `nexus.tenant.evals.run` under the new
   reviewed purpose `task.evaluation`, routed to the `agents` queue: it needs query embeddings, so
   it runs on the agent-worker. Usage is attributed to the task.
3. **Same answering as `/v1/rag/query`**: retrieval options, score floor, context budget, prompt
   profile and decline detection.
4. **Deterministic scoring, no model judge**: `missed_documents`, `should_decline`,
   `should_answer`, `missing_phrase`, `forbidden_phrase`. A run's summary: pass rate, retrieval
   hit rate (cases naming documents), declines, failure counts, mean and p95 latency.
5. **Results** keep the answer (≤ 4,000 characters), the retrieved document ids and the failure
   codes, readable by `evals:read`. Results are append-only; a redelivered task resumes at the
   first unscored case. Cancellation is checked between cases.
6. **Database** (migration 0026): run state machine trigger, immutable datasets/cases/results,
   RLS, column grants, no deletion.

## Consequences
- Evaluation answers are stored, unlike agent passages: `evals:read` holders (owners, admins,
  developers, members) see them; all of them already have `documents:read`.
- An evaluation occupies the agent-worker's single slot while it runs; agent runs queue behind it.

## Open decisions
- Model-graded criteria (an LLM judge) and comparing two runs side by side.
- Scheduled evaluations and alerting on regressions.
