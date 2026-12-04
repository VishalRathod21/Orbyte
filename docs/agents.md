# Agents (Phase 5)

An agent is a workspace-defined assistant that answers from the workspace's documents in one or
more bounded steps. Design and trade-offs: [ADR-0044](adr/0044-agent-runtime.md). API reference:
[product/api-contract.md](product/api-contract.md#agents-phase-5-adr-0044).

## Templates

| Template | Steps | Model calls | Tools |
|---|---|---|---|
| `rag_qa` | retrieve → answer | 1 | none |
| `tool_loop` | plan → (act → plan)* → finish | one per plan step | from the agent's allow-list (`search_documents`, registered tools `tool:<id>`) |

Both use the platform's grounding rules: passages are untrusted data inside `<source>` blocks,
answers cite `[S#]`, a decline uses `INSUFFICIENT_EVIDENCE`, quarantined documents are never
retrieved, and cited sentences are validated. Workspace instructions are appended *below* the
platform rules and cannot override them.

In `tool_loop` the model must answer with one JSON object:
`{"tool": "search_documents", "arguments": {"query": "..."}}` or `{"final": "..."}`. Anything else
is rejected (twice in a row fails the run). A tool outside the allow-list is never executed.

## Limits

| Setting (per agent) | Default | Range |
|---|---|---|
| `max_steps` | 8 | 1–20 |
| `max_tool_calls` | 4 | 0–10 |
| `timeout_seconds` | 300 | 10–900 |
| `max_output_tokens` (per model call) | 512 | 16–4,096 |
| `sources` (passages per search) | 5 | 1–10 |

Per workspace: `NEXUS_AGENT_MAX_ACTIVE_RUNS_PER_WORKSPACE` (default 3) queued or running runs;
every model call also counts against `NEXUS_LLM_REQUESTS_PER_DAY_PER_WORKSPACE` when it is set.

## A run's life

1. A member starts a run (`POST /v1/agents/{id}/runs`). The run is stored `queued` and a task is
   published to the `agents` queue. (A run continuing after an approval goes to
   `agents_priority` and runs on the agent-resume-worker, Milestone 2.1; see
   [background-tasks.md](background-tasks.md).)
2. The agent-worker claims it (`running`), copies the agent's configuration into the checkpoint and
   sets the deadline.
3. Each step: cancellation, deadline and step limit are checked; the node runs; an event and a
   checkpoint are written.
4. The run ends `succeeded` (output: answer and citation metadata), `failed` or `timed_out` (with
   an `error_code`), or `cancelled`. The checkpoint is cleared.

If the worker dies, the message is delivered again and the run resumes at its last checkpoint
with the same deadline. The redelivery waits until the dead worker's lock lease has lapsed, at
most `NEXUS_TASK_LOCK_LEASE_SECONDS` (default 60 s); see
[background-tasks.md](background-tasks.md#leased-locks-f1-fix-crash-recovery). The step that was
interrupted runs again, except for an approved tool call: it is claimed in the database with a
compare-and-set before it is sent, so it is sent once, even if two executors overlap. If they
do overlap, the one that falls behind stops at its next event and writes nothing after the run
has finished or paused (MW-1). It also cannot end a run the other executor paused for approval:
a worker ends only a run that is still `running`, in one conditional database update (MW-2).
Before the
F1 fix (2026-11-29), such a run stayed `running` until cancelled. Cancelling a queued run, or a running one whose worker has not reported for two
minutes, ends it at once.

## Running it

The `agent-worker` service runs agent runs and evaluations; the `agent-resume-worker` service
(the same image and settings, queue `agents_priority`) continues runs after an approval. Both
need:

- the embedding model cache (like the ingest-worker);
- a models file with a **local, standard-tier** alias (`NEXUS_LLM_MODELS_FILE`), and the alias as
  `NEXUS_RAG_MODEL_ALIAS` or the agent's own `model`. `deploy/compose/rag.override.example.yml`
  sets both for the api and the two agent workers;
- a model server: `deploy/compose/ollama.override.yml` puts both agent workers on `llm_net`;
- for tools, the same `NEXUS_MCP_SERVERS_FILE` as the api.

External and quality-tier models are refused for agents, whatever the workspace's opt-ins.

## Privacy

- A run is visible to the member who started it and to managers (`agents:manage`).
- Stored: the input, the answer, the citations' metadata, events with names and counts. Not
  stored after the run: passage text and the model transcript.
- Model usage is recorded in the usage ledger as the task `task.agent_run`, without a user id.

## Not yet

No UI. No LangGraph (download not approved). MCP tools (Phase 6) and approvals for tools with
side effects (Phase 7): see [tools.md](tools.md). Answers have secrets and payment data redacted
(`output.redacted`).
