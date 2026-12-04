# ADR-0044: Agent runtime: bounded graph executor, durable runs and a dedicated agent-worker

- **Status:** Accepted (Phase 5, agent runtime)
- **Date:** 2026-11-28
- **Narrows:** the implementation plan's agent runtime (LangGraph with a PostgreSQL checkpointer).
  LangGraph is not installed, and downloading it needs the owner's approval. This ADR delivers a
  bounded runtime without new dependencies and keeps the stored shapes compatible with LangGraph.

## Context
Nexus answers questions (`/v1/rag/query`, conversations) in the request. An agent is a workspace-
defined assistant that may take several steps (search, read the results, search again, answer).
Such a run must survive a worker restart, must be stoppable, must never loop forever, and must
never let a model execute anything or reach a provider the workspace has not allowed. Phase 7
(guardrails and human approval) and Phase 6 (MCP tools) will build on it.

## Decision
1. **Agents are configuration, never code.** A definition picks a platform template (`rag_qa` or
   `tool_loop`) and bounded parameters, validated before storage: model alias, instructions
   (≤ 2,000 characters, placed *below* the platform rules), `max_steps` 1–20, `max_tool_calls`
   0–10, `timeout_seconds` 10–900, `max_output_tokens` 16–4,096, `sources` 1–10 and an allow-list
   of tools. Phase 5 has one built-in, read-only tool: `search_documents`.
2. **A small, bounded graph executor** (`modules/agents/graph.py`): named async nodes over a JSON
   state, a conditional next node, a checkpoint after every node. Before every step it checks the
   cancellation flag, the run's wall-clock deadline and the step limit; each node runs under
   `asyncio.timeout(remaining)`. A cycle runs out of steps (`step_limit`). The shapes (state dict,
   named nodes, checkpoint per step) match LangGraph's, so a template can move to it later.
3. **Templates.** `rag_qa`: retrieve, then answer (one model call). `tool_loop`: the model must
   reply with exactly one JSON object, a tool call or the final answer. A tool outside the allow-
   list is never executed; two malformed replies in a row fail the run (`model_protocol_error`);
   beyond `max_tool_calls` the model is told to answer. Tool results are returned as numbered,
   untrusted sources. Answers get the same grounding as `/v1/rag/query`: `[S#]` citations, the
   decline marker, answer validation, quarantined documents excluded.
4. **Durable runs with a database-enforced lifecycle** (migration 0023). `agent_runs.status`
   follows a fixed state machine in a trigger (queued → running | cancelled; running → succeeded |
   failed | timed_out | cancelled | awaiting_approval; awaiting_approval → running | cancelled |
   timed_out | failed). Terminal states never change, a cancel request cannot be withdrawn,
   counters only increase, identity and input never change. Events are append-only with
   gap-free sequence numbers from a trigger. Row-level security confines all three tables to the
   tenant; `nexus_app` may update only the listed columns and delete nothing.
5. **Execution in a tenant task** under the new reviewed purpose `task.agent_run`: no user,
   tenant-confined by RLS, model calls only through the gateway's **system path** (local,
   standard-tier routes; external and quality routes are refused before anything is sent; usage
   is recorded to the task and its purpose). A run is claimed once (queued → running in a locked
   transaction); a redelivered message for a running run resumes at the checkpoint's next node
   with the same deadline; a finished run is skipped. The configuration is copied into the
   checkpoint at claim time; a run whose agent changed version after the request fails with
   `agent_changed` rather than running a definition its requester did not see.
6. **A dedicated agent-worker.** Agent runs need query embeddings, and only dedicated workers may
   load the embedding model (ADR-0026). The `agents` queue moves from the general worker to a new
   `agent-worker` (`--queues=agents --pool=threads --concurrency=1`): one process, one run at a
   time, one model instance; scale with replicas. `nexus worker` accepts exactly this shape as the
   second embedding worker. With the Ollama override it joins `llm_net`; the general worker does not.
7. **What is kept.** The stored output holds the answer and the citations' metadata (document,
   chunk, offsets, score), never passage text (as conversations, ADR-0042). The checkpoint, which
   holds passages and the model transcript, is cleared when the run finishes. Events carry names
   and counts only.
8. **API** (user sessions only; an agent and a run record their creator): definitions need
   `agents:read` / `agents:manage`; starting a run needs `agents:run`, `documents:read` and
   `chat:use`; a member sees and cancels their own runs, managers see all. Starts are serialised
   per workspace (transaction advisory lock), so the active-run limit
   (`NEXUS_AGENT_MAX_ACTIVE_RUNS_PER_WORKSPACE`, default 3) and the `Idempotency-Key` cannot be
   raced. A run's events can be polled or streamed (Server-Sent Events).

## Consequences
- No new dependency or image. A deployment gains one container (`agent-worker`, about the
  ingest-worker's size; not measured).
- The agent-worker holds the Qdrant admin key like every worker (ADR-0022), although runs only
  read. A read-only worker role would be tighter; left open.
- Runs are executed only when a models file with a local, standard-tier route and a model server
  are configured on the agent-worker; otherwise the API refuses to create such agents and the
  worker fails a run with `agent_model_unavailable`, sending nothing.
- `awaiting_approval` is allowed by the database but never entered in Phase 5 (Phase 7).

## Amendment (Milestone 2.1, 2026-11-30): a reserved pool for approval resumes
Runs continuing after an approval (`nexus.tenant.agents.resume`, queue `agents_priority` since
Milestone 2) run on a second service, `agent-resume-worker`
(`--queues=agents_priority --pool=threads --concurrency=1`): the same image, settings and model
access as the agent-worker, which consumes only `agents` again. `nexus worker` accepts this as the
third embedding shape and refuses a worker on both queues. Reason: Milestone 2 let one worker
consume both queues; on RabbitMQ 4.x that needed the deprecated global QoS and still gave only a
statistical head start (docs/reports/milestone-2, section 3.3). A reserved pool makes a resume
wait only for other resumes. Cost: one more container that loads the embedding model; with one
replica, a crashed resume worker delays resumes until it restarts. Measurements:
docs/reports/milestone-2.1.

## Open decisions
- LangGraph adoption (download approval); the executor is a drop-in boundary.
- A sweeper for runs whose worker died and whose message was lost (today: redelivery resumes them;
  a cancel ends a run whose heartbeat is older than two minutes).
- Read-only Qdrant access for the agent-worker.
- Per-run token budget beyond `max_output_tokens` per call (the workspace's daily request quota,
  ADR-0041, already applies to every model call).
