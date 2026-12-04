import { describe, expect, it } from "vitest";
import type { AgentRunEvent } from "@/api/types";
import type { ApiClient } from "@/api/client";
import {
  approvalOutcome,
  describeEvent,
  elapsedMs,
  errorText,
  formatDuration,
  isActive,
  readOutput,
  runStages,
  runStatus,
} from "./presentation";
import { fetchTimeline } from "./queries";

const ev = (seq: number, type: string, payload: Record<string, unknown> = {}): AgentRunEvent => ({
  seq,
  type,
  payload,
  created_at: new Date(1_700_000_000_000 + seq * 1000).toISOString(),
});

describe("run status", () => {
  it("maps every backend status to a word and a tone, and never hides an unknown one", () => {
    expect(runStatus("awaiting_approval")).toMatchObject({
      label: "Awaiting approval",
      tone: "warning",
      live: false,
    });
    expect(runStatus("running")).toMatchObject({ label: "Running", tone: "info", live: true });
    expect(runStatus("timed_out")).toMatchObject({ label: "Timed out", tone: "danger" });
    expect(runStatus("paused_by_operator")).toMatchObject({
      label: "paused_by_operator",
      tone: "neutral",
    });
  });

  it("treats queued, running and awaiting_approval as active (repository.py ACTIVE)", () => {
    for (const s of ["queued", "running", "awaiting_approval"]) expect(isActive(s)).toBe(true);
    for (const s of ["succeeded", "failed", "timed_out", "cancelled"])
      expect(isActive(s)).toBe(false);
  });

  it("explains known error codes and shows unknown ones by code", () => {
    expect(errorText("deadline")).toBe("The run reached its time limit.");
    expect(errorText("approval_mismatch")).toMatch(/differed from the one that was approved/);
    expect(errorText("brand_new_code")).toBe("Stopped with code brand_new_code.");
    expect(errorText(null)).toBeNull();
  });
});

describe("stage rail", () => {
  const states = (status: string, events: AgentRunEvent[] = [], started: string | null = "x") =>
    runStages({ status, started_at: started }, events).map((s) => s.state);

  it("follows the run status and never runs ahead of the server", () => {
    expect(states("queued", [], null)).toEqual(["current", "upcoming", "upcoming", "upcoming"]);
    expect(states("running")).toEqual(["done", "current", "upcoming", "upcoming"]);
    expect(states("awaiting_approval", [ev(1, "approval_requested")])).toEqual([
      "done",
      "done",
      "current",
      "upcoming",
    ]);
  });

  it("marks approval as done when one was requested, skipped when none was", () => {
    expect(states("succeeded", [ev(1, "approval_requested")])).toEqual([
      "done",
      "done",
      "done",
      "done",
    ]);
    expect(states("succeeded")).toEqual(["done", "done", "skipped", "done"]);
  });

  it("shows failures on the last stage, and a run cancelled before it started as never running", () => {
    expect(states("timed_out")).toEqual(["done", "done", "skipped", "failed"]);
    const cancelled = runStages({ status: "cancelled", started_at: null }, []);
    expect(cancelled.map((s) => s.state)).toEqual(["done", "done", "skipped", "done"]);
    expect(cancelled.at(-1)?.label).toBe("Cancelled");
  });
});

describe("event descriptions", () => {
  it("describes every event type the runner records, from its real payload", () => {
    expect(
      describeEvent(
        ev(1, "started", {
          template: "tool_loop",
          agent_version: 2,
          max_steps: 8,
          timeout_seconds: 300,
        }),
      ),
    ).toMatchObject({
      kind: "start",
      title: "Run started",
      detail: "template tool_loop · agent v2 · up to 8 steps · 300 s limit",
    });
    expect(
      describeEvent(ev(2, "step", { node: "plan", next: "act", step: 1, duration_ms: 4210 })),
    ).toMatchObject({
      title: "Step 1 · plan",
      detail: "then act · 4.2 s",
    });
    expect(
      describeEvent(ev(3, "step", { node: "answer", next: "__end__", step: 2, duration_ms: 80 }))
        .detail,
    ).toBe("then finish · 80 ms");
    expect(describeEvent(ev(4, "retrieved", { passages: 1 })).detail).toBe("1 passage found");
    expect(
      describeEvent(ev(5, "tool_result", { tool: "docs.search", passages: 5, new: 2 })),
    ).toMatchObject({
      title: "Called docs.search",
      detail: "5 passages · 2 new",
      tone: "success",
    });
    expect(
      describeEvent(
        ev(6, "tool_result", {
          tool: "status.check",
          is_error: true,
          withheld: 2, // runner.py: the number of sentences withheld from the model
          truncated: true,
          chars: 12,
          duration_ms: 30011,
        }),
      ),
    ).toMatchObject({
      title: "status.check returned an error",
      detail: "12 characters · truncated · 2 sentences withheld · 30 s",
      tone: "danger",
    });
    expect(
      describeEvent(ev(7, "tool_refused", { tool: "x", reason: "tool_call_limit" })).detail,
    ).toBe("Because the run reached its tool-call limit.");
    expect(
      describeEvent(
        ev(8, "approval_requested", { tool: "helpdesk.create_ticket", expires_in_seconds: 900 }),
      ),
    ).toMatchObject({
      title: "Waiting for approval to call helpdesk.create_ticket",
      detail: "Expires 15 min after the request",
    });
    expect(describeEvent(ev(9, "answered", { status: "insufficient_evidence" }))).toMatchObject({
      title: "Not enough evidence to answer",
      tone: "warning",
    });
    expect(
      describeEvent(ev(10, "finished", { status: "timed_out", error_code: "deadline", steps: 5 })),
    ).toMatchObject({
      title: "Run timed out",
      detail: "5 steps · The run reached its time limit.",
      tone: "danger",
    });
  });

  it("never presents an unknown tool outcome as a refusal or a success (Milestone 2.2)", () => {
    const lost = describeEvent(
      ev(1, "tool_outcome_unknown", { tool: "wiki.delete_page", reason: "outcome_not_recorded" }),
    );
    expect(lost).toMatchObject({ kind: "unknown", tone: "warning" });
    expect(lost.title).toBe("Outcome unknown: wiki.delete_page");
    expect(lost.detail).toContain("It was not sent again.");
    expect(lost.detail).toContain("Check the target system.");
    expect(lost.title).not.toMatch(/refused|called|succeeded/i);
    const timeout = describeEvent(
      ev(2, "tool_outcome_unknown", { tool: "x", reason: "tool_server_timeout" }),
    );
    expect(timeout.detail).toContain("didn't answer in time");
    expect(
      describeEvent(ev(3, "tool_outcome_unknown", { tool: "x", reason: "reconcile_x" })).detail,
    ).toContain("couldn't confirm");
    expect(describeEvent(ev(4, "tool_outcome_unknown", {})).detail).toContain(
      "Orbyte couldn't confirm what happened.",
    );
    // Not executed (confirmed): the transport codes of a refusal read as such.
    expect(
      describeEvent(ev(5, "tool_refused", { tool: "x", reason: "tool_server_unreachable" })).detail,
    ).toBe("Because the tool server couldn't be reached.");
    // A reconciled idempotent call says so.
    expect(
      describeEvent(
        ev(6, "tool_result", { tool: "x", is_error: false, reconciled: true, chars: 3 }),
      ).detail,
    ).toBe("3 characters · recovered after a worker restart");
    expect(describeEvent(ev(7, "approval_decided", { decision: "approved" }))).toMatchObject({
      kind: "approval",
      title: "Call approved",
    });
    expect(describeEvent(ev(8, "approval_decided", { decision: "rejected" })).title).toBe(
      "Call rejected",
    );
  });

  it("maps every recorded approval outcome, and only approved calls have one", () => {
    const approved = { status: "approved", executed: true };
    expect(approvalOutcome({ ...approved, outcome: "succeeded" })).toMatchObject({
      label: "Succeeded",
      tone: "success",
    });
    expect(approvalOutcome({ ...approved, outcome: "failed" })).toMatchObject({
      label: "Failed",
      tone: "danger",
    });
    expect(approvalOutcome({ ...approved, outcome: "refused" })).toMatchObject({
      label: "Not executed",
    });
    const unknown = approvalOutcome({ ...approved, outcome: "unknown" });
    expect(unknown).toMatchObject({ label: "Outcome unknown", tone: "warning" });
    expect(unknown?.detail).toContain("may or may not have run");
    expect(approvalOutcome({ ...approved, outcome: null })?.label).toBe("In progress");
    expect(approvalOutcome({ status: "approved", executed: false, outcome: null })?.label).toBe(
      "Not run yet",
    );
    expect(approvalOutcome({ status: "rejected", executed: false, outcome: null })).toBeNull();
    expect(approvalOutcome({ status: "pending", executed: false })).toBeNull();
  });

  it("shows an unknown event by its type and survives a malformed payload", () => {
    expect(describeEvent(ev(1, "checkpoint_saved"))).toMatchObject({
      kind: "other",
      title: "checkpoint_saved",
    });
    expect(describeEvent({ type: "step", payload: { node: 3, step: "x" } as never }).title).toBe(
      "Step · step",
    );
  });

  it("formats durations", () => {
    expect(formatDuration(null)).toBeNull();
    expect(formatDuration(412)).toBe("412 ms");
    expect(formatDuration(6200)).toBe("6.2 s");
    expect(formatDuration(42_000)).toBe("42 s");
    expect(formatDuration(301_000)).toBe("5 min 1 s");
    expect(elapsedMs("2026-01-01T00:00:00Z", "2026-01-01T00:00:06.200Z")).toBe(6200);
    expect(elapsedMs(null, null)).toBeNull();
  });
});

describe("stored output", () => {
  it("reads the runner's output and drops citations without a document", () => {
    const view = readOutput({
      status: "answered",
      answer: "Kept for 24 months [S1].",
      unsupported_sentences: ["Maybe longer."],
      redacted: ["email"],
      citations: [
        {
          label: "S1",
          document_id: "d1",
          filename: "a.md",
          chunk_index: 0,
          score: 0.8,
          cited: true,
        },
        { label: "S2", filename: "no-id.md" },
        "garbage",
      ],
    });
    expect(view).toEqual({
      status: "answered",
      answer: "Kept for 24 months [S1].",
      unsupported: ["Maybe longer."],
      redacted: ["email"],
      citations: [
        {
          label: "S1",
          documentId: "d1",
          filename: "a.md",
          chunkIndex: 0,
          score: 0.8,
          cited: true,
          availability: "available", // absent in the stored record: available
        },
      ],
    });
    expect(readOutput(null)).toBeNull();
  });
});

describe("timeline polling", () => {
  it("asks only for events after the last one held and merges without duplicates", async () => {
    const calls: Array<Record<string, unknown>> = [];
    const run = { id: "r1", status: "running" } as never;
    const api = {
      get: async (_path: string, options: { query: Record<string, unknown> }) => {
        calls.push(options.query);
        return { run, events: [ev(2, "step"), ev(3, "retrieved")] };
      },
    } as unknown as ApiClient;
    const merged = await fetchTimeline(
      api,
      { run, events: [ev(1, "started"), ev(2, "step")] },
      "r1",
    );
    expect(calls[0]).toMatchObject({ after: 2 });
    expect(merged.events.map((e) => e.seq)).toEqual([1, 2, 3]);
    const first = await fetchTimeline(api, undefined, "r1");
    expect(calls[1]).toMatchObject({ after: 0 });
    expect(first.events.map((e) => e.seq)).toEqual([2, 3]);
  });
});
