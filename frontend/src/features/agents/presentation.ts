/**
 * The one mapping from the agent API's vocabulary to words and tones (pure: unit-tested).
 *
 * Sources: backend/src/nexus/modules/agents (repository.py statuses, runner.py / graph.py /
 * templates.py event types and payloads). Nothing here invents a state: an unknown status or
 * event type is shown by its code, never hidden or guessed.
 */
import type { StatusTone } from "@/components/ui/feedback";
import type { AgentRunEvent, AgentRunOut } from "@/api/types";

export type RunStatus =
  | "queued"
  | "running"
  | "awaiting_approval"
  | "succeeded"
  | "failed"
  | "timed_out"
  | "cancelled";

/** repository.py: ACTIVE and TERMINAL. */
export const ACTIVE_STATUSES: readonly string[] = ["queued", "running", "awaiting_approval"];
export const TERMINAL_STATUSES: readonly string[] = [
  "succeeded",
  "failed",
  "timed_out",
  "cancelled",
];

const STATUS: Record<RunStatus, { label: string; tone: StatusTone }> = {
  queued: { label: "Queued", tone: "neutral" },
  running: { label: "Running", tone: "info" },
  awaiting_approval: { label: "Awaiting approval", tone: "warning" },
  succeeded: { label: "Succeeded", tone: "success" },
  failed: { label: "Failed", tone: "danger" },
  timed_out: { label: "Timed out", tone: "danger" },
  cancelled: { label: "Cancelled", tone: "neutral" },
};

export function runStatus(status: string): { label: string; tone: StatusTone; live: boolean } {
  const known = STATUS[status as RunStatus];
  return {
    label: known?.label ?? status,
    tone: known?.tone ?? "neutral",
    live: status === "running" || status === "queued",
  };
}

export function isActive(status: string): boolean {
  return ACTIVE_STATUSES.includes(status);
}

/** Error codes the runner records (runner.py, graph.py, service.py), in plain words. */
const ERROR_TEXT: Record<string, string> = {
  deadline: "The run reached its time limit.",
  step_limit: "The run reached its step limit.",
  unknown_node: "The agent's plan reached a step it doesn't have.",
  retrieval_unavailable: "Document search was unavailable.",
  retrieval_failed: "Document search failed.",
  gateway_saturated: "The model gateway was at capacity.",
  model_protocol_error: "The model's replies didn't follow the tool protocol.",
  approval_mismatch: "The tool call differed from the one that was approved.",
  internal_error: "Orbyte hit an internal error.",
  lost_checkpoint: "The run's saved progress was lost.",
  agent_changed: "The agent changed after the run was queued.",
  agent_disabled: "The agent was disabled.",
  agent_not_found: "The agent no longer exists.",
  agent_model_unavailable: "The agent's model isn't available.",
  agents_disabled_by_policy: "Agents are turned off for this workspace.",
  invalid_agent_config: "The agent's configuration is invalid.",
};

export function errorText(code: string | null | undefined): string | null {
  if (!code) return null;
  return ERROR_TEXT[code] ?? `Stopped with code ${code}.`;
}

// ----------------------------------------------------------------------------- stages

export type StageState = "done" | "current" | "upcoming" | "failed" | "skipped";

export interface Stage {
  id: "queued" | "running" | "approval" | "finished";
  label: string;
  state: StageState;
}

/**
 * The stage rail, derived only from `run.status` and from whether an approval was ever requested
 * (an `approval_requested` event). It never runs ahead of the server.
 */
export function runStages(
  run: Pick<AgentRunOut, "status" | "started_at">,
  events: readonly AgentRunEvent[],
): Stage[] {
  const status = run.status;
  const askedApproval = events.some((e) => e.type === "approval_requested");
  const terminal = TERMINAL_STATUSES.includes(status);
  const started = run.started_at !== null || status !== "queued";
  const finishedLabel = terminal ? runStatus(status).label : "Finished";
  const bad = status === "failed" || status === "timed_out";

  const queued: Stage = {
    id: "queued",
    label: "Queued",
    state: status === "queued" ? "current" : "done",
  };
  const running: Stage = {
    id: "running",
    label: "Running",
    state:
      status === "running"
        ? "current"
        : status === "queued"
          ? "upcoming"
          : started
            ? "done"
            : "skipped",
  };
  const approval: Stage = {
    id: "approval",
    label: "Approval",
    state:
      status === "awaiting_approval"
        ? "current"
        : askedApproval
          ? "done"
          : terminal
            ? "skipped"
            : "upcoming",
  };
  const finished: Stage = {
    id: "finished",
    label: finishedLabel,
    state: terminal ? (bad ? "failed" : "done") : "upcoming",
  };
  return [queued, running, approval, finished];
}

// ----------------------------------------------------------------------------- events

export type EventKind =
  | "start"
  | "step"
  | "search"
  | "tool"
  | "refused"
  | "unknown"
  | "approval"
  | "answer"
  | "finish"
  | "warning"
  | "other";

export interface EventView {
  kind: EventKind;
  title: string;
  detail: string | null;
  tone: StatusTone;
}

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" && v ? v : null);

export function formatDuration(ms: number | null): string | null {
  if (ms === null) return null;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} s`;
  const minutes = Math.floor(ms / 60_000);
  return `${minutes} min ${Math.round((ms % 60_000) / 1000)} s`;
}

const REFUSAL_TEXT: Record<string, string> = {
  approval_rejected: "the approval was rejected",
  // Runs before Milestone 2.2 only: the backend now records such a call as "outcome unknown".
  already_executed: "it had already been claimed by an earlier attempt",
  tool_call_limit: "the run reached its tool-call limit",
  invalid_arguments: "the model's arguments didn't match the tool's schema",
  sensitive_data: "its arguments contained sensitive data",
  tool_not_found: "the tool isn't registered",
  tool_name_collision: "two tools share its name",
  tool_server_not_configured: "its tool server isn't configured",
  tools_disabled_by_policy: "tools are turned off for this workspace",
  // Not executed: nothing was sent, or the tool server refused the request (Milestone 2.2).
  tool_client_unavailable: "no tool client is configured on the worker",
  tool_server_unreachable: "the tool server couldn't be reached",
  tool_server_error: "the tool server refused the request",
  tool_server_rejected: "the tool server rejected the request",
  tool_server_redirected: "the tool server tried to redirect the request",
  tool_server_session_expired: "the tool server's session had expired",
};

/**
 * Why a call's outcome is unknown (event `tool_outcome_unknown`, Milestone 2.2). The call MAY have
 * run: this is never shown as a refusal or a success.
 */
const UNKNOWN_TEXT: Record<string, string> = {
  outcome_not_recorded:
    "A worker stopped after the call was claimed, before its result was recorded. It was not sent again.",
  tool_server_timeout: "The call was sent but the tool server didn't answer in time.",
  tool_server_unreachable: "The call was sent but the connection was lost before the answer.",
  tool_server_error: "The call was sent but the tool server failed while handling it.",
  tool_server_response_too_large: "The tool answered, but the answer was too large to read.",
  tool_server_protocol_error: "The tool answered, but the answer couldn't be read.",
};

export function unknownOutcomeText(reason: string | null): string {
  if (reason?.startsWith("reconcile_")) {
    return "Recovery after a worker restart couldn't confirm what happened.";
  }
  return (reason && UNKNOWN_TEXT[reason]) ?? "Orbyte couldn't confirm what happened.";
}

export interface OutcomeView {
  label: string;
  tone: StatusTone;
  detail: string;
}

/**
 * The outcome recorded on an approval (ApprovalOut.outcome, Milestone 2.2). It is authoritative:
 * when it differs from what the run's events say, this is what happened.
 */
export function approvalOutcome(approval: {
  status: string;
  executed: boolean;
  outcome?: string | null;
}): OutcomeView | null {
  if (approval.status !== "approved") return null;
  switch (approval.outcome) {
    case "succeeded":
      return { label: "Succeeded", tone: "success", detail: "The tool ran and reported success." };
    case "failed":
      return { label: "Failed", tone: "danger", detail: "The tool ran and reported an error." };
    case "refused":
      return {
        label: "Not executed",
        tone: "neutral",
        detail: "The call was not executed: the tool was unavailable or refused the request.",
      };
    case "unknown":
      return {
        label: "Outcome unknown",
        tone: "warning",
        detail:
          "The call may or may not have run, and it will not be sent again. Check the target system before trying again.",
      };
    case null:
    case undefined:
      return approval.executed
        ? {
            label: "In progress",
            tone: "info",
            detail: "The call was sent; its outcome isn't recorded yet.",
          }
        : { label: "Not run yet", tone: "neutral", detail: "The run hasn't made the call yet." };
    default:
      return { label: approval.outcome, tone: "neutral", detail: "" };
  }
}

const ANSWER_TEXT: Record<string, string> = {
  answered: "Answered from the retrieved passages",
  insufficient_evidence: "Not enough evidence to answer",
  no_evidence: "No relevant documents",
  not_generated: "No answer generated",
};

export function answerStatusText(status: string | null | undefined): string {
  if (!status) return "No answer";
  return ANSWER_TEXT[status] ?? status;
}

const joinParts = (...parts: Array<string | null | false>) =>
  parts.filter(Boolean).join(" · ") || null;

/** Plain words for one stored event. Payload fields are read defensively. */
export function describeEvent(event: Pick<AgentRunEvent, "type" | "payload">): EventView {
  const p = (event.payload ?? {}) as Record<string, unknown>;
  switch (event.type) {
    case "started":
      return {
        kind: "start",
        title: "Run started",
        detail: joinParts(
          str(p.template) && `template ${str(p.template)}`,
          num(p.agent_version) !== null && `agent v${num(p.agent_version)}`,
          num(p.max_steps) !== null && `up to ${num(p.max_steps)} steps`,
          num(p.timeout_seconds) !== null && `${num(p.timeout_seconds)} s limit`,
        ),
        tone: "info",
      };
    case "step": {
      const node = str(p.node) ?? "step";
      const next = str(p.next);
      return {
        kind: "step",
        title: `Step ${num(p.step) ?? ""}`.trim() + ` · ${node}`,
        detail: joinParts(
          next && (next === "__end__" ? "then finish" : `then ${next}`),
          formatDuration(num(p.duration_ms)),
        ),
        tone: "neutral",
      };
    }
    case "retrieved": {
      const n = num(p.passages) ?? 0;
      return {
        kind: "search",
        title: "Searched the documents",
        detail: `${n} ${n === 1 ? "passage" : "passages"} found`,
        tone: "neutral",
      };
    }
    case "tool_result": {
      const tool = str(p.tool) ?? "tool";
      if (p.passages !== undefined) {
        const n = num(p.passages) ?? 0;
        const fresh = num(p.new);
        return {
          kind: "tool",
          title: `Called ${tool}`,
          detail: joinParts(
            `${n} ${n === 1 ? "passage" : "passages"}`,
            fresh !== null && `${fresh} new`,
          ),
          tone: "success",
        };
      }
      const failed = p.is_error === true;
      // `withheld` is the number of instruction-like sentences withheld from the model.
      const withheld = num(p.withheld) ?? 0;
      return {
        kind: "tool",
        title: failed ? `${tool} returned an error` : `Called ${tool}`,
        detail: joinParts(
          num(p.chars) !== null && `${num(p.chars)} characters`,
          p.truncated === true && "truncated",
          withheld > 0 && `${withheld} ${withheld === 1 ? "sentence" : "sentences"} withheld`,
          p.reconciled === true && "recovered after a worker restart",
          formatDuration(num(p.duration_ms)),
        ),
        tone: failed ? "danger" : "success",
      };
    }
    case "tool_refused": {
      const reason = str(p.reason);
      return {
        kind: "refused",
        title: `Refused ${str(p.tool) ?? "a tool call"}`,
        detail: reason ? `Because ${REFUSAL_TEXT[reason] ?? reason}.` : null,
        tone: "warning",
      };
    }
    case "tool_outcome_unknown":
      return {
        kind: "unknown",
        title: `Outcome unknown: ${str(p.tool) ?? "a tool call"}`,
        detail: `${unknownOutcomeText(str(p.reason))} Check the target system.`,
        tone: "warning",
      };
    case "approval_decided": {
      const approved = str(p.decision) === "approved";
      return {
        kind: "approval",
        title: approved ? "Call approved" : "Call rejected",
        detail: null,
        tone: approved ? "success" : "neutral",
      };
    }
    case "approval_requested": {
      const ttl = num(p.expires_in_seconds);
      return {
        kind: "approval",
        title: `Waiting for approval to call ${str(p.tool) ?? "a tool"}`,
        detail: ttl !== null ? `Expires ${Math.round(ttl / 60)} min after the request` : null,
        tone: "warning",
      };
    }
    case "model_reply_rejected":
      return {
        kind: "warning",
        title: "Model reply rejected",
        detail: str(p.reason) ? `Reason: ${str(p.reason)}` : null,
        tone: "warning",
      };
    case "answered":
      return {
        kind: "answer",
        title: answerStatusText(str(p.status)),
        detail: null,
        tone: str(p.status) === "answered" ? "success" : "warning",
      };
    case "finished": {
      const status = str(p.status) ?? "finished";
      const view = runStatus(status);
      return {
        kind: "finish",
        title: `Run ${view.label.toLowerCase()}`,
        detail: joinParts(
          num(p.steps) !== null && `${num(p.steps)} ${num(p.steps) === 1 ? "step" : "steps"}`,
          errorText(str(p.error_code)),
        ),
        tone: view.tone,
      };
    }
    default:
      return { kind: "other", title: event.type, detail: null, tone: "neutral" };
  }
}

/** Seconds between two ISO timestamps, or null. */
export function elapsedMs(from: string | null, to: string | null, now = Date.now()): number | null {
  if (!from) return null;
  const end = to ? Date.parse(to) : now;
  const start = Date.parse(from);
  return Number.isFinite(start) && Number.isFinite(end) ? Math.max(0, end - start) : null;
}

/** The stored output (runner.py `_output`), read defensively. */
export interface RunOutputView {
  status: string | null;
  answer: string | null;
  unsupported: string[];
  redacted: string[];
  citations: Array<{
    label: string;
    documentId: string;
    filename: string;
    chunkIndex: number | null;
    score: number | null;
    cited: boolean;
    /** Milestone 4: available | deleted | quarantined | unavailable (absent: available). */
    availability: string;
  }>;
}

export function readOutput(output: AgentRunOut["output"]): RunOutputView | null {
  if (!output || typeof output !== "object") return null;
  const o = output as Record<string, unknown>;
  const list = (v: unknown) =>
    Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  const citations = Array.isArray(o.citations)
    ? o.citations.flatMap((c) => {
        if (!c || typeof c !== "object") return [];
        const r = c as Record<string, unknown>;
        const documentId = str(r.document_id);
        if (!documentId) return [];
        return [
          {
            label: str(r.label) ?? "",
            documentId,
            filename: str(r.filename) ?? "Document",
            chunkIndex: num(r.chunk_index),
            score: num(r.score),
            cited: r.cited === true,
            availability: str(r.availability) ?? "available",
          },
        ];
      })
    : [];
  return {
    status: str(o.status),
    answer: str(o.answer),
    unsupported: list(o.unsupported_sentences),
    redacted: list(o.redacted),
    citations,
  };
}
