# ADR-0005: LangGraph with PostgreSQL checkpointing for durable agents

- **Status:** Accepted (implementation in M5)
- **Date:** 2026-11-21

## Context
Agent runs are long, cost money, call external tools with side effects, and may pause for human
approval for hours. Worker crashes and deploys must not lose or duplicate work.

## Decision
- Orchestrate agents as LangGraph state graphs built from a small set of parameterized templates.
  User-supplied code is not allowed.
- Persist a checkpoint to PostgreSQL after every step, with `thread_id = agent_runs.id`.
- Use `interrupt()` for human-in-the-loop approval. No worker is held while waiting; the run is
  re-enqueued after the decision.
- Mirror business state in `agent_runs`, alongside the checkpoint's execution state.
- Recovery:
  - Workers update a heartbeat; a beat reaper re-enqueues stale runs.
  - A Redis lock per run prevents double execution.
  - Side-effecting tool calls carry idempotency keys, so a resumed run never repeats them.

## Consequences
- Crash recovery, resume and time-travel debugging come built in.
- Checkpoint tables grow, so a retention job is needed. Graph versions are pinned per run.

## Alternatives considered
- **Temporal:** excellent durability, but another stateful cluster to operate.
- **Free-form multi-agent frameworks:** harder to test, secure and reason about.
