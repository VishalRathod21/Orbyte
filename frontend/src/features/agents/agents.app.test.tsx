/**
 * Agents, approvals, the Developer page and the Overview operations band against the fake
 * backend (src/test/fakeAgents.ts, which follows the agents/approvals/tools modules' rules).
 */
import { screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it } from "vitest";
import { TENANTS, USER_ID } from "@/test/fakeBackend";
import { OTHER_USER } from "@/test/fakeAgents";
import { createWorld, renderApp, signedIn, type World } from "@/test/renderApp";

const A = TENANTS.a.id;
const BASE = ["tenant:read", "members:read", "documents:read", "chat:use", "gateway:use"];
const OWNER = [
  ...BASE,
  "documents:write",
  "audit:read",
  "tenant:update",
  "agents:read",
  "agents:run",
  "agents:manage",
  "approvals:decide",
  "tools:manage",
  "observability:read",
  "billing:read",
];
const MEMBER = [...BASE, "agents:read", "agents:run"];

async function world(permissions = OWNER): Promise<World> {
  const w = createWorld();
  w.server.permissions = permissions;
  await signedIn(w);
  return w;
}

function seedWaiting(w: World, createdBy = OTHER_USER) {
  const agent = w.server.agents.seedAgent(A, {
    name: "Vendor risk analyst",
    template: "tool_loop",
  });
  const run = w.server.agents.seedRun(
    A,
    agent,
    {
      input: "File a ticket for each critical risk",
      status: "awaiting_approval",
      started_at: new Date(Date.now() - 60_000).toISOString(),
      step_count: 3,
      tool_calls: 1,
      created_by: createdBy,
    },
    [
      {
        type: "started",
        payload: { template: "tool_loop", agent_version: 1, max_steps: 8, timeout_seconds: 300 },
      },
      { type: "tool_result", payload: { tool: "docs.search", passages: 5, new: 5 } },
      {
        type: "approval_requested",
        payload: { tool: "helpdesk.create_ticket", expires_in_seconds: 900 },
      },
    ],
  );
  const approval = w.server.agents.seedApproval(A, run, {
    tool: "helpdesk.create_ticket",
    server_tool: "create_ticket",
    requested_by: createdBy,
  });
  return { agent, run, approval };
}

describe("navigation and permissions", () => {
  it("shows Agents only with agents:read, and the pending-approval count to approvers", async () => {
    const w = await world();
    seedWaiting(w);
    renderApp("/w/acme", w);
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const agents = await within(nav).findByRole("link", { name: /Agents/ });
    expect(await within(agents).findByLabelText("1 waiting for approval")).toBeInTheDocument();
    expect(within(nav).getByRole("link", { name: /Developer/ })).toBeInTheDocument();
  });

  it("hides Agents without agents:read and refuses the route", async () => {
    const w = await world(BASE);
    renderApp("/w/acme/agents", w);
    expect(await screen.findByRole("heading", { name: "No access" })).toBeInTheDocument();
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).queryByRole("link", { name: /Agents/ })).toBeNull();
    expect(w.server.calls).not.toContain("GET /v1/approvals");
  });
});

describe("runs", () => {
  it("lists runs with their status, work and agent, newest first", async () => {
    const w = await world();
    const agent = w.server.agents.seedAgent(A, { name: "Policy assistant" });
    w.server.agents.seedRun(A, agent, {
      input: "Older question",
      status: "succeeded",
      step_count: 2,
    });
    w.server.agents.seedRun(A, agent, {
      input: "Newest question",
      status: "failed",
      error_code: "retrieval_unavailable",
    });
    renderApp("/w/acme/agents", w);
    const list = await screen.findByRole("region", { name: "Agent runs" });
    const rows = await within(list).findAllByRole("link");
    expect(rows[0]).toHaveTextContent("Newest question");
    expect(rows[0]).toHaveTextContent("Failed");
    expect(rows[0]).toHaveTextContent("Document search was unavailable.");
    expect(rows[1]).toHaveTextContent("Older question");
    expect(rows[1]).toHaveTextContent("Policy assistant · v1");
    expect(rows[1]).toHaveTextContent("2 steps");
  });

  it("shows an empty state with a way to the agents", async () => {
    const w = await world();
    renderApp("/w/acme/agents", w);
    expect(await screen.findByRole("heading", { name: "No agent runs yet" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View agents" })).toHaveAttribute(
      "href",
      "/w/acme/agents/definitions",
    );
  });

  it("shows a member only their own runs (the backend filters; the UI shows what it gets)", async () => {
    const w = await world(MEMBER);
    const agent = w.server.agents.seedAgent(A);
    w.server.agents.seedRun(A, agent, { input: "Mine", created_by: USER_ID });
    w.server.agents.seedRun(A, agent, { input: "Someone else's", created_by: OTHER_USER });
    renderApp("/w/acme/agents", w);
    expect(await screen.findByText("Mine")).toBeInTheDocument();
    expect(screen.queryByText("Someone else's")).toBeNull();
    expect(screen.queryByRole("link", { name: /Approvals/ })).toBeNull();
  });
});

describe("run detail", () => {
  it("shows the stage rail, the timeline in order and the blocking approval", async () => {
    const w = await world();
    const { run } = seedWaiting(w);
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    expect(
      await screen.findByRole("heading", { name: "File a ticket for each critical risk" }),
    ).toBeInTheDocument();
    const rail = screen.getByRole("list", { name: "Run stages" });
    const current = within(rail)
      .getAllByRole("listitem")
      .find((li) => li.getAttribute("aria-current") === "step");
    expect(current).toHaveTextContent("Approval");
    const timeline = screen.getByRole("list", { name: "Execution timeline" });
    const items = within(timeline).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("Run started");
    expect(items[1]).toHaveTextContent("Called docs.search");
    expect(items[2]).toHaveTextContent("Waiting for approval to call helpdesk.create_ticket");
    expect(timeline).toHaveTextContent(/refreshing every 2.5 s/);
    const card = await screen.findByRole("article", {
      name: "Approval for helpdesk.create_ticket",
    });
    expect(within(card).getByText(/"priority": "high"/)).toBeInTheDocument();
    // Milestone 6: long arguments scroll inside this block, so the keyboard must reach it.
    const shown = within(card).getByRole("region", {
      name: "Arguments for helpdesk.create_ticket",
    });
    expect(shown).toHaveAttribute("tabindex", "0");
  });

  it("approves the tool call with a note; the run continues and polling picks it up", async () => {
    const w = await world();
    const { run, approval } = seedWaiting(w);
    const { user } = renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const card = await screen.findByRole("article", {
      name: "Approval for helpdesk.create_ticket",
    });
    await user.type(within(card).getByLabelText("Note (optional)"), "Critical finding");
    await user.click(within(card).getByRole("button", { name: "Approve" }));
    expect(await screen.findByText("Tool call approved")).toBeInTheDocument();
    expect(w.server.received[`/v1/approvals/${approval.id}/approve`]).toEqual([
      { note: "Critical finding" },
    ]);
    await waitFor(() => expect(screen.getAllByText("Running").length).toBeGreaterThan(0));
  });

  it("sends one decision for a double click (found against the real stack)", async () => {
    const w = await world();
    const { run, approval } = seedWaiting(w);
    const { user } = renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const card = await screen.findByRole("article", {
      name: "Approval for helpdesk.create_ticket",
    });
    await user.dblClick(within(card).getByRole("button", { name: "Approve" }));
    expect(await screen.findByText("Tool call approved", { exact: true })).toBeInTheDocument();
    expect(w.server.received[`/v1/approvals/${approval.id}/approve`]).toHaveLength(1);
    expect(screen.queryByText("Decision not saved")).toBeNull();
  });

  it("never offers Approve on your own run's request (approval_self_decision)", async () => {
    const w = await world();
    const { run } = seedWaiting(w, USER_ID);
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const card = await screen.findByRole("article", {
      name: "Approval for helpdesk.create_ticket",
    });
    expect(within(card).queryByRole("button", { name: "Approve" })).toBeNull();
    expect(card).toHaveTextContent("comes from your own run");
  });

  function seedUnknownOutcome(w: World, outcome: "succeeded" | "unknown") {
    const agent = w.server.agents.seedAgent(A, { name: "Wiki janitor", template: "tool_loop" });
    const run = w.server.agents.seedRun(
      A,
      agent,
      {
        input: "Delete the old VPN page",
        status: "succeeded",
        started_at: new Date(Date.now() - 90_000).toISOString(),
        finished_at: new Date(Date.now() - 10_000).toISOString(),
        step_count: 4,
        tool_calls: 1,
        created_by: OTHER_USER,
      },
      [{ type: "started", payload: { template: "tool_loop" } }],
    );
    const approval = w.server.agents.seedApproval(A, run, {
      tool: "wiki_delete_page",
      server: "wiki",
      server_tool: "delete_page",
      status: "approved",
      executed: true,
      outcome,
      arguments: null,
      decided_at: new Date(Date.now() - 60_000).toISOString(),
    });
    w.server.agents.addEvent(run.id, "approval_requested", {
      tool: "wiki_delete_page",
      approval_id: approval.id,
      expires_in_seconds: 3600,
    });
    w.server.agents.addEvent(run.id, "approval_decided", {
      approval_id: approval.id,
      decision: "approved",
    });
    w.server.agents.addEvent(run.id, "tool_outcome_unknown", {
      tool: "wiki_delete_page",
      reason: "outcome_not_recorded",
    });
    w.server.agents.addEvent(run.id, "finished", { status: "succeeded", steps: 4 });
    return run;
  }

  it("shows the approval's recorded outcome as authoritative when the run's history says unknown", async () => {
    const w = await world();
    const run = seedUnknownOutcome(w, "succeeded");
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const timeline = await screen.findByRole("list", { name: "Execution timeline" });
    expect(timeline).toHaveTextContent("Outcome unknown: wiki_delete_page");
    expect(timeline).toHaveTextContent("Call approved");
    expect(timeline).not.toHaveTextContent(/Refused wiki_delete_page/);
    const calls = await screen.findByRole("region", { name: "Approved tool calls" });
    expect(await within(calls).findByText("Succeeded")).toBeInTheDocument();
    expect(calls).toHaveTextContent("The approval record is authoritative: the call succeeded.");
  });

  it("never shows an unknown approval outcome as a success or a refusal", async () => {
    const w = await world();
    const run = seedUnknownOutcome(w, "unknown");
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const calls = await screen.findByRole("region", { name: "Approved tool calls" });
    expect(await within(calls).findByText("Outcome unknown")).toBeInTheDocument();
    expect(calls).toHaveTextContent("Check the target system before trying again.");
    expect(calls).not.toHaveTextContent(/Succeeded|Not executed|authoritative/);
  });

  it("does not ask for the run's approvals without approvals:decide", async () => {
    const w = await world(MEMBER);
    const run = seedUnknownOutcome(w, "unknown");
    w.server.agents.runs.find((r) => r.id === run.id)!.created_by = USER_ID;
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const timeline = await screen.findByRole("list", { name: "Execution timeline" });
    expect(timeline).toHaveTextContent("Outcome unknown: wiki_delete_page");
    expect(screen.queryByRole("region", { name: "Approved tool calls" })).toBeNull();
    expect(Object.keys(w.server.received).some((k) => k.startsWith("/v1/approvals/"))).toBe(false);
  });

  it("cancels an active run after confirmation", async () => {
    const w = await world();
    const { run } = seedWaiting(w);
    const { user } = renderApp(`/w/acme/agents/runs/${run.id}`, w);
    await user.click(await screen.findByRole("button", { name: "Cancel run" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Cancel run" }));
    await waitFor(() => expect(screen.getAllByText("Cancelled").length).toBeGreaterThan(0));
    expect(w.server.agents.approvals[0]?.status).toBe("cancelled");
    expect(await screen.findByText("Run cancelled")).toBeInTheDocument();
  });

  it("shows a finished run's answer with citation chips and links to its sources", async () => {
    const w = await world();
    const agent = w.server.agents.seedAgent(A);
    const doc = w.server.documents.seed(A, { filename: "retention.md" });
    const run = w.server.agents.seedRun(A, agent, {
      input: "How long are tickets kept?",
      status: "succeeded",
      started_at: new Date(Date.now() - 10_000).toISOString(),
      finished_at: new Date().toISOString(),
      output: {
        status: "answered",
        answer: "For 24 months [S1].",
        unsupported_sentences: [],
        citations: [
          {
            label: "S1",
            document_id: doc.id,
            filename: "retention.md",
            chunk_index: 0,
            score: 0.87,
            cited: true,
          },
        ],
        redacted: [],
      },
    });
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const result = await screen.findByRole("region", { name: "Result" });
    expect(within(result).getByText("Answered from the retrieved passages")).toBeInTheDocument();
    expect(within(result).getAllByText("S1").length).toBeGreaterThanOrEqual(2);
    expect(within(result).getByRole("link", { name: /retention\.md/ })).toHaveAttribute(
      "href",
      `/w/acme/knowledge/${doc.id}`,
    );
    expect(screen.queryByRole("button", { name: "Cancel run" })).toBeNull();
    expect(screen.getByText("No events were recorded for this run.")).toBeInTheDocument();
    expect(screen.queryByText(/refreshing every/)).toBeNull();
  });

  it("shows a deleted or quarantined source as such, without a link (Milestone 4)", async () => {
    const w = await world();
    const agent = w.server.agents.seedAgent(A);
    const run = w.server.agents.seedRun(A, agent, {
      input: "How long are tickets kept?",
      status: "succeeded",
      started_at: new Date(Date.now() - 10_000).toISOString(),
      finished_at: new Date().toISOString(),
      output: {
        status: "answered",
        answer: "For 24 months [S1]. Archived after a year [S2].",
        unsupported_sentences: [],
        citations: [
          {
            label: "S1",
            document_id: "d-1",
            filename: "retention.md",
            chunk_index: 0,
            score: 0.9,
            cited: true,
            availability: "deleted",
          },
          {
            label: "S2",
            document_id: "d-2",
            filename: "archive.md",
            chunk_index: 1,
            score: 0.8,
            cited: true,
            availability: "quarantined",
          },
        ],
        redacted: [],
      },
    });
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const result = await screen.findByRole("region", { name: "Result" });
    expect(within(result).queryByRole("link", { name: /retention\.md/ })).toBeNull();
    expect(within(result).queryByRole("link", { name: /archive\.md/ })).toBeNull();
    expect(result).toHaveTextContent("Source deleted.");
    expect(result).toHaveTextContent("Source quarantined.");
    expect(within(result).queryByRole("note")).toBeNull(); // it does cite documents
  });

  it("says when an answer cites no document: tool output is not evidence (Milestone 4)", async () => {
    const w = await world();
    const agent = w.server.agents.seedAgent(A, { template: "tool_loop" });
    const run = w.server.agents.seedRun(A, agent, {
      input: "Delete the old VPN page",
      status: "succeeded",
      started_at: new Date(Date.now() - 10_000).toISOString(),
      finished_at: new Date().toISOString(),
      output: {
        status: "answered",
        answer: "I deleted the page.",
        unsupported_sentences: [],
        citations: [],
        redacted: [],
      },
    });
    renderApp(`/w/acme/agents/runs/${run.id}`, w);
    const result = await screen.findByRole("region", { name: "Result" });
    expect(within(result).getByRole("note")).toHaveTextContent("This answer cites no document.");
  });

  it("says when a run doesn't exist (or isn't the caller's)", async () => {
    const w = await world();
    renderApp("/w/acme/agents/runs/missing", w);
    expect(await screen.findByRole("heading", { name: "Run not found" })).toBeInTheDocument();
  });

  it("has no serious accessibility violation", async () => {
    const w = await world();
    const { run } = seedWaiting(w);
    const { container } = renderApp(`/w/acme/agents/runs/${run.id}`, w);
    await screen.findByRole("article", { name: "Approval for helpdesk.create_ticket" });
    const result = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(
      result.violations
        .filter((v) => v.impact === "serious" || v.impact === "critical")
        .map((v) => v.id),
    ).toEqual([]);
  });
});

describe("approvals and agents", () => {
  it("says above the approvals that they are not live in the public demo (A6)", async () => {
    const w = await world();
    renderApp("/w/acme/agents/approvals", w);
    const note = await screen.findByRole("note", { name: "About approvals in the public demo" });
    expect(note).toHaveTextContent("Approvals are not available live in the public demo.");
    expect(
      within(note).getByRole("link", { name: "Watch the pre-recorded approval demonstration" }),
    ).toHaveAttribute("href", "/demo/approval-demonstration.webm");
    // Shown with an empty inbox too: the notice does not depend on the list.
    expect(await screen.findByText("Nothing is waiting for approval")).toBeInTheDocument();
    // The standard profile keeps its explanation; the cloud demo's wording is not shown.
    expect(note).toHaveTextContent("The public demo runs only the small llama3.2:3b model");
    expect(note).toHaveTextContent("qwen3:14b");
    expect(note).not.toHaveTextContent("No inference model runs");
  });

  it("says in the cloud demo that no model runs there, and never that llama3.2:3b does", async () => {
    const meta = document.createElement("meta");
    meta.name = "orbyte-public-demo"; // what the cloud demo's edge puts into every page
    meta.content = "1";
    document.head.append(meta);
    try {
      const w = await world();
      renderApp("/w/acme/agents/approvals", w);
      const note = await screen.findByRole("note", { name: "About approvals in the public demo" });
      expect(note).toHaveTextContent("Approvals are not available live in the public demo.");
      expect(note).toHaveTextContent("No inference model runs in this public demo.");
      expect(note).toHaveTextContent("It is retrieval-only");
      expect(note).toHaveTextContent("pre-recorded walkthrough made on a separate workstation");
      expect(
        within(note).getByRole("link", { name: "Watch the pre-recorded approval demonstration" }),
      ).toHaveAttribute("href", "/demo/approval-demonstration.webm");
      expect(note).not.toHaveTextContent(/runs only/i);
      expect(note).not.toHaveTextContent(/llama|qwen/i);
    } finally {
      meta.remove();
    }
  });

  it("lists waiting approvals and switches to every request", async () => {
    const w = await world();
    const { run } = seedWaiting(w);
    w.server.agents.seedApproval(A, run, {
      status: "rejected",
      tool: "helpdesk.close_ticket",
      note: "Not now",
    });
    const { user } = renderApp("/w/acme/agents/approvals", w);
    expect(
      await screen.findByRole("article", { name: "Approval for helpdesk.create_ticket" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("article", { name: "Approval for helpdesk.close_ticket" }),
    ).toBeNull();
    await user.click(screen.getByRole("button", { name: "All requests" }));
    expect(
      await screen.findByRole("article", { name: "Approval for helpdesk.close_ticket" }),
    ).toHaveTextContent("Not now");
  });

  it("starts a run with one idempotency key and opens it", async () => {
    const w = await world();
    w.server.agents.seedAgent(A, { name: "Policy assistant" });
    w.server.agents.seedAgent(A, { name: "Retired helper", enabled: false });
    const { user, router } = renderApp("/w/acme/agents/definitions", w);
    const retired = await screen.findByRole("article", { name: "Retired helper" });
    expect(within(retired).getByRole("button", { name: "Start run" })).toBeDisabled();
    await user.click(
      within(screen.getByRole("article", { name: "Policy assistant" })).getByRole("button", {
        name: "Start run",
      }),
    );
    const dialog = await screen.findByRole("dialog");
    await user.type(
      within(dialog).getByLabelText("What should the agent do?"),
      "Which expenses need a receipt?",
    );
    await user.click(within(dialog).getByRole("button", { name: "Start run" }));
    await waitFor(() =>
      expect(router.state.location.pathname).toMatch(/^\/w\/acme\/agents\/runs\//),
    );
    expect(
      await screen.findByRole("heading", { name: "Which expenses need a receipt?" }),
    ).toBeInTheDocument();
    expect(w.server.agents.idempotency.size).toBe(1);
  });
});

describe("developer page", () => {
  it("shows the API quick start, models, provider health, usage and tools", async () => {
    const w = await world();
    w.server.agents.providers.push({
      provider: "ollama",
      configured: true,
      external: false,
      circuit: "open",
      reachable: false,
      consecutive_failures: 3,
      retry_after_seconds: 20,
      routes: ["fast"],
    });
    w.server.agents.servers.push({
      alias: "helpdesk",
      host: "helpdesk.internal",
      available: true,
      external: false,
    });
    renderApp("/w/acme/developer", w);
    expect(await screen.findByRole("heading", { name: "Call the API" })).toBeInTheDocument();
    expect(screen.getByText(/X-API-Key: \$NEXUS_API_KEY/)).toBeInTheDocument();
    // Milestone 6: the example scrolls sideways on a phone, so the keyboard must reach it
    // (axe "scrollable-region-focusable", found in the browser on a 390 px screen).
    const example = screen.getByRole("region", { name: "Example request" });
    expect(example.tagName).toBe("PRE");
    expect(example).toHaveAttribute("tabindex", "0");
    expect(await screen.findByText("Paused after failures")).toBeInTheDocument();
    expect(screen.getByText(/Unreachable · 3 failures · retry in 20 s/)).toBeInTheDocument();
    expect(await screen.findByText("helpdesk")).toBeInTheDocument();
    expect(await screen.findByText(/No tools registered/)).toBeInTheDocument();
    expect(await screen.findByText("No model calls in this period.")).toBeInTheDocument();
  });

  it("names the permission a block needs instead of calling the API", async () => {
    const w = await world(BASE);
    renderApp("/w/acme/developer", w);
    expect(await screen.findByText("observability:read")).toBeInTheDocument();
    expect(screen.getByText("billing:read")).toBeInTheDocument();
    expect(screen.getByText("agents:read")).toBeInTheDocument();
    expect(w.server.calls).not.toContain("GET /v1/llm/providers");
    expect(w.server.calls).not.toContain("GET /v1/tools");
  });
});

describe("overview operations", () => {
  it("shows runs, approvals, tools and model calls to owners", async () => {
    const w = await world();
    seedWaiting(w);
    w.server.documents.seed(A, { filename: "handbook.md" });
    renderApp("/w/acme", w);
    const band = await screen.findByRole("region", { name: "Workspace operations" });
    expect(within(band).getByText("Waiting for approval")).toBeInTheDocument();
    expect(within(band).getByText("Tool calls blocked on a decision")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Recent agent runs" })).toBeInTheDocument();
  });

  it("is absent for a role that can't read it", async () => {
    const w = await world(BASE);
    w.server.documents.seed(A, { filename: "handbook.md" });
    renderApp("/w/acme", w);
    await screen.findByRole("region", { name: "Knowledge Base status" });
    expect(screen.queryByRole("region", { name: "Workspace operations" })).toBeNull();
    expect(w.server.calls).not.toContain("GET /v1/admin/overview");
  });
});
