# ADR-0046: Human approval of tool calls with side effects, and agent guardrails

- **Status:** Accepted (Phase 7, guardrails and human-in-the-loop)
- **Date:** 2026-11-28
- **Builds on:** ADR-0044 (agent runs), ADR-0045 (tools; side-effecting tools must require approval).

## Context
Phase 6 allowed read-only tools only. Workspaces also want agents to act (file a ticket, update a
page), which must never happen without a person deciding, and must happen exactly as decided.
Agents must also not send secrets or payment data to tools, nor store them in answers.

## Decision
1. **Registration.** A tool the operator did not vouch read-only is registered with
   `requires_approval = true` (the database already requires it for any non-read-only tool).
2. **Pause.** When the model calls such a tool, its arguments are validated and screened (point 6);
   the run stores one `approval_requests` row with the exact arguments and their SHA-256, saves its
   checkpoint at the paused step together with the time it had left, and becomes
   `awaiting_approval`. Nothing is sent to the tool.
3. **Decision** (`approvals:decide`: owners, admins, approvers): a request shows the tool, the
   server, the exact arguments, the agent and the run's input. **The person who started the run
   can never decide** (service check and database trigger; the refusal is audited). Approve or
   reject with an optional note; the decision is audited.
4. **Resume.** A decision moves the run back to `running` with the remaining time and publishes
   `nexus.tenant.agents.resume` (as the approver; key `resume:<approval id>`). The paused step runs
   again without asking the model: an approved call executes with the **stored** arguments,
   verified against their hash, and is marked executed **before** the call, so a redelivery never
   executes it twice (Milestone 2.2: it continues with the recorded outcome, or records the
   outcome as unknown; see the amendment); a rejection tells the model the call was
   rejected, with the approver's note. Arguments are cleared once executed, rejected, expired or
   cancelled; the hash stays as evidence.
5. **Expiry and cancellation.** A request expires after `NEXUS_AGENT_APPROVAL_TTL_SECONDS`
   (default 24 h); its run ends `timed_out` (`approval_expired`). Expiry is applied when requests
   are listed or decided (no background sweeper yet). Cancelling a waiting run cancels its request.
6. **Guardrails** (deterministic detectors, `modules/guardrails`): tool arguments containing a
   private key, a known credential format or labelled high-entropy secret, a Luhn-valid card number
   or a valid IBAN are refused before any approval or call (`sensitive_data`); the same findings are
   replaced by `[REDACTED]` in a run's stored answer (`output.redacted` lists the kinds).
7. **Database** (migration 0025): lifecycle trigger (pending → approved | rejected | expired |
   cancelled; decided rows immutable except clearing arguments and marking executed; a decision
   must be recorded by the current user; executed only after an approval), one pending request per
   run, RLS, column grants, no deletion.

## Consequences
- An approver sees the requester's question and the call's arguments: sharing them is the point.
- If publishing the resume fails, the decision stands and the run is `running` without a worker;
  it can be cancelled (stale-heartbeat rule) and the API returns 503 `approval_resume_failed`.
- Guardrails apply to agent runs only; `/v1/rag/query` and conversations are unchanged.

## Amendment (Milestone 2.2, 2026-11-30): the outcome of an approved call
The claim before the call stays: an approved call is sent at most once. What was missing is what
happened next. If the worker died between the claim and the end of the step, the next executor
reported `tool_refused: already_executed`, although the call may have run (observed in the
Milestone 2.1 crash tests: the side effect happened once, the run said "refused").

- **Outcome on the approval** (migration 0027): `outcome` = `succeeded` (the tool returned a
  result), `failed` (it returned an error), `refused` (confirmed not executed: nothing was sent, or
  the server refused the request with a redirect, 4xx or JSON-RPC error), `unknown` (it may have
  run). Recorded together with the run event in one transaction, with the screened result the
  model was shown (`outcome_result`, cleared when the run finishes, like the checkpoint). A
  recorded outcome is final, except `unknown` → `succeeded`/`failed` when the truth arrives later.
- **Classification of the answer** (every tool call, approved or not): a failure before
  `tools/call` is sent, or a refusal by the server, is `refused`; a timeout or dropped connection
  after sending, a 5xx or an unreadable answer is `unknown` (event `tool_outcome_unknown`, new),
  never `tool_refused`.
- **Recovery** by the next executor of a claimed call: a recorded outcome is used as it is
  (nothing is sent). With no recorded outcome, a tool the operator declared in `idempotent_tools`
  is sent again with the same idempotency key (`params._meta["io.nexus/idempotency-key"]` =
  `approval:<id>`; its arguments are kept until the outcome is recorded); its answer is the
  outcome. Every other tool is never sent again: the outcome is recorded `unknown`
  (`outcome_not_recorded`), audited (`agent.tool_outcome_unknown`) and the model is told to have
  the user check the target system.
- MCP has no standard idempotency or status lookup, so reconciliation exists only where the
  operator vouches for the server's deduplication; Nexus cannot verify that claim.

## Open decisions
- A sweeper for expired requests (today: lazy expiry).
- Approval policies (several approvers, per-tool approver groups, auto-approve rules).
- Model-based or configurable guardrails beyond the deterministic detectors; guardrails for
  `/v1/rag/query` and conversations.
