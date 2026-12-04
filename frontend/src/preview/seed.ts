/**
 * Fixture data for the preview mode: a fictional workspace with a realistic mix of document,
 * run and approval states. Every value goes through the fakes' own seed helpers, so the shapes
 * are the API's. Nothing here is real data.
 */
import type { ToolOut } from "@/api/types";
import { OTHER_USER } from "@/test/fakeAgents";
import type { FakeBackend } from "@/test/fakeBackend";

const MIN = 60_000;
const minutesAgo = (m: number) => new Date(Date.now() - m * MIN).toISOString();
const minutesFromNow = (m: number) => new Date(Date.now() + m * MIN).toISOString();

export function seedPreview(server: FakeBackend, tenantId: string): void {
  const docs = server.documents;
  const caller = { tenantId, userId: "99999999-0000-4000-8000-000000000009" };
  const retention = docs.seed(tenantId, {
    filename: "support-ticket-retention.md",
    size: 7_204,
    createdAt: minutesAgo(3_200),
  });
  const seeded = [
    { filename: "security-review-checklist.md", size: 18_420, minutes: 2_900 },
    { filename: "vendor-onboarding-policy.md", size: 9_812, minutes: 2_400 },
    { filename: "incident-response-runbook.md", size: 31_077, minutes: 1_980 },
    { filename: "travel-and-expense-policy.md", size: 12_303, minutes: 1_440 },
    { filename: "data-retention-schedule.txt", size: 6_221, minutes: 900 },
    { filename: "q3-architecture-decisions.md", size: 24_550, minutes: 300 },
  ];
  let scheduleId = "";
  for (const s of seeded) {
    const doc = docs.seed(tenantId, {
      filename: s.filename,
      size: s.size,
      createdAt: minutesAgo(s.minutes),
      updatedAt: minutesAgo(s.minutes - 2),
    });
    if (s.filename === "data-retention-schedule.txt") scheduleId = doc.id;
    docs.record(caller, "document.uploaded", "document", doc.id, { filename: s.filename });
  }
  const flagged = docs.seed(tenantId, {
    filename: "partner-faq-imported.md",
    trust: "flagged",
    findings: 3,
    createdAt: minutesAgo(120),
  });
  docs.record(caller, "document.uploaded", "document", flagged.id, { filename: flagged.filename });
  docs.seed(tenantId, {
    filename: "board-minutes-scan.txt",
    status: "failed",
    errorCode: "unsupported_encoding",
    createdAt: minutesAgo(45),
  });
  docs.seed(tenantId, {
    filename: "pricing-memo-2026.md",
    status: "processing",
    createdAt: minutesAgo(1),
    updatedAt: minutesAgo(0),
  });
  docs.record(caller, "invitation.created", "invitation", "inv-1", { role: "member" });
  seedAgents(server, tenantId, retention.id, scheduleId);
}

function seedAgents(
  server: FakeBackend,
  tenantId: string,
  retentionId: string,
  scheduleId: string,
) {
  // The preview user is an owner, with the agent, tool and observability permissions owners hold.
  server.permissions.push(
    "agents:read",
    "agents:run",
    "agents:manage",
    "approvals:decide",
    "tools:manage",
    "observability:read",
    "billing:read",
    "apikeys:manage",
    "members:manage",
  );
  const a = server.agents;
  const policy = a.seedAgent(tenantId, {
    name: "Policy assistant",
    description: "Answers questions about company policy from the Knowledge Base.",
    template: "rag_qa",
    config: { max_steps: 4, sources: 5, model: "fast" },
    version: 3,
  });
  const ops = a.seedAgent(tenantId, {
    name: "Vendor risk analyst",
    description: "Reviews security documents and files follow-up tickets in the helpdesk.",
    template: "tool_loop",
    config: {
      max_steps: 8,
      max_tool_calls: 4,
      model: "quality",
      tools: ["docs.search", "helpdesk.create_ticket"],
    },
    version: 2,
  });
  a.seedAgent(tenantId, {
    name: "Onboarding guide",
    description: "Walks new hires through the handbook.",
    template: "rag_qa",
    enabled: false,
  });

  a.seedRun(
    tenantId,
    ops,
    {
      input: "Check the status page integration and open a ticket if the vendor SLA is breached",
      status: "timed_out",
      error_code: "deadline",
      created_at: minutesAgo(190),
      started_at: minutesAgo(190),
      finished_at: minutesAgo(185),
      step_count: 5,
      tool_calls: 2,
      created_by: OTHER_USER,
    },
    [
      {
        type: "started",
        payload: { template: "tool_loop", agent_version: 2, max_steps: 8, timeout_seconds: 300 },
        msAfterStart: 0,
      },
      {
        type: "step",
        payload: { node: "plan", next: "act", step: 1, duration_ms: 4210 },
        msAfterStart: 4300,
      },
      {
        type: "tool_result",
        payload: { tool: "docs.search", passages: 4, new: 4 },
        msAfterStart: 5100,
      },
      {
        type: "step",
        payload: { node: "act", next: "plan", step: 2, duration_ms: 812 },
        msAfterStart: 5200,
      },
      {
        type: "step",
        payload: { node: "plan", next: "act", step: 3, duration_ms: 6840 },
        msAfterStart: 12100,
      },
      {
        type: "tool_result",
        payload: {
          tool: "status.check",
          is_error: true,
          withheld: false,
          truncated: false,
          chars: 112,
          duration_ms: 30011,
        },
        msAfterStart: 42200,
      },
      { type: "model_reply_rejected", payload: { reason: "malformed_reply" }, msAfterStart: 49800 },
      {
        type: "finished",
        payload: { status: "timed_out", error_code: "deadline", steps: 5 },
        msAfterStart: 300000,
      },
    ],
  );
  a.seedRun(
    tenantId,
    policy,
    {
      input: "What is the retention period for support tickets?",
      status: "succeeded",
      created_at: minutesAgo(64),
      started_at: minutesAgo(64),
      finished_at: new Date(Date.now() - 64 * MIN + 6200).toISOString(),
      step_count: 2,
      tool_calls: 0,
      output: {
        status: "answered",
        answer:
          "Support tickets are kept for 24 months after they are closed [S1]. Tickets that contain payment details are anonymised after 90 days [S2].",
        unsupported_sentences: [],
        citations: [
          {
            label: "S1",
            document_id: retentionId,
            chunk_id: "c-1",
            filename: "support-ticket-retention.md",
            chunk_index: 0,
            char_start: 0,
            char_end: 410,
            score: 0.8712,
            cited: true,
            hop: 1,
            found_by: "vector",
          },
          {
            label: "S2",
            document_id: scheduleId,
            chunk_id: "c-2",
            filename: "data-retention-schedule.txt",
            chunk_index: 2,
            char_start: 820,
            char_end: 1240,
            score: 0.7934,
            cited: true,
            hop: 1,
            found_by: "lexical",
          },
          {
            label: "S3",
            document_id: scheduleId,
            chunk_id: "c-3",
            filename: "data-retention-schedule.txt",
            chunk_index: 4,
            char_start: 1640,
            char_end: 2010,
            score: 0.612,
            cited: false,
            hop: 1,
            found_by: "vector",
          },
        ],
        tool_calls: 0,
        redacted: [],
      },
    },
    [
      {
        type: "started",
        payload: { template: "rag_qa", agent_version: 3, max_steps: 4, timeout_seconds: 300 },
        msAfterStart: 0,
      },
      { type: "retrieved", payload: { passages: 3 }, msAfterStart: 410 },
      {
        type: "step",
        payload: { node: "retrieve", next: "answer", step: 1, duration_ms: 402 },
        msAfterStart: 420,
      },
      { type: "answered", payload: { status: "answered" }, msAfterStart: 6100 },
      {
        type: "step",
        payload: { node: "answer", next: "__end__", step: 2, duration_ms: 5671 },
        msAfterStart: 6110,
      },
      {
        type: "finished",
        payload: { status: "succeeded", error_code: null, steps: 2 },
        msAfterStart: 6200,
      },
    ],
  );
  a.seedRun(
    tenantId,
    policy,
    {
      input: "Which travel expenses need a receipt?",
      status: "cancelled",
      created_at: minutesAgo(30),
      finished_at: minutesAgo(29),
    },
    [{ type: "finished", payload: { status: "cancelled", error_code: null, steps: 0 } }],
  );
  const waiting = a.seedRun(
    tenantId,
    ops,
    {
      input:
        "Summarise open vendor risks from the security reviews and file a ticket for each critical one",
      status: "awaiting_approval",
      created_at: minutesAgo(4),
      started_at: minutesAgo(4),
      deadline_at: minutesFromNow(18),
      step_count: 3,
      tool_calls: 1,
      created_by: OTHER_USER,
    },
    [
      {
        type: "started",
        payload: { template: "tool_loop", agent_version: 2, max_steps: 8, timeout_seconds: 1500 },
        msAfterStart: 0,
      },
      {
        type: "step",
        payload: { node: "plan", next: "act", step: 1, duration_ms: 5120 },
        msAfterStart: 5200,
      },
      {
        type: "tool_result",
        payload: { tool: "docs.search", passages: 5, new: 5 },
        msAfterStart: 6000,
      },
      {
        type: "step",
        payload: { node: "act", next: "plan", step: 2, duration_ms: 790 },
        msAfterStart: 6100,
      },
      {
        type: "step",
        payload: { node: "plan", next: "act", step: 3, duration_ms: 7310 },
        msAfterStart: 13500,
      },
      {
        type: "approval_requested",
        payload: { tool: "helpdesk.create_ticket", approval_id: "p", expires_in_seconds: 900 },
        msAfterStart: 13700,
      },
    ],
  );
  a.seedApproval(tenantId, waiting, {
    agent_name: ops.name,
    tool: "helpdesk.create_ticket",
    server: "helpdesk",
    server_tool: "create_ticket",
    arguments: {
      title: "Vendor Northwind: MFA not enforced for admin console",
      priority: "critical",
      source: "security-review-checklist.md [S2]",
    },
    requested_at: minutesAgo(3),
  });
  a.seedRun(
    tenantId,
    policy,
    {
      input: "Summarise the changes in the Q3 architecture decisions",
      status: "running",
      created_at: minutesAgo(0.4),
      started_at: minutesAgo(0.4),
      deadline_at: minutesFromNow(5),
      step_count: 1,
    },
    [
      {
        type: "started",
        payload: { template: "rag_qa", agent_version: 3, max_steps: 4, timeout_seconds: 300 },
        msAfterStart: 0,
      },
      { type: "retrieved", payload: { passages: 5 }, msAfterStart: 380 },
      {
        type: "step",
        payload: { node: "retrieve", next: "answer", step: 1, duration_ms: 371 },
        msAfterStart: 390,
      },
    ],
  );

  const now = new Date().toISOString();
  const tool = (patch: Partial<ToolOut>): ToolOut & { tenantId: string } => ({
    tenantId,
    id: `t-${patch.ref ?? "x"}`,
    description: "",
    input_schema: { type: "object" },
    created_at: now,
    created_by: "99999999-0000-4000-8000-000000000009",
    updated_at: now,
    version: 1,
    enabled: true,
    read_only: true,
    requires_approval: false,
    usable: true,
    unusable_reason: null,
    server: "docs",
    tool: "x",
    ref: "x",
    ...patch,
  });
  a.tools.push(
    tool({
      server: "helpdesk",
      tool: "create_ticket",
      ref: "helpdesk.create_ticket",
      description: "Open a ticket in the IT helpdesk.",
      read_only: false,
      requires_approval: true,
    }),
    tool({
      server: "helpdesk",
      tool: "search_tickets",
      ref: "helpdesk.search_tickets",
      description: "Search existing helpdesk tickets.",
    }),
    tool({
      server: "status",
      tool: "check",
      ref: "status.check",
      description: "Read a vendor status page.",
      usable: false,
      unusable_reason: "tool_server_not_configured",
    }),
  );
  a.servers.push(
    { alias: "helpdesk", host: "helpdesk.internal:8443", available: true, external: false },
    { alias: "status", host: "status-proxy.internal:9000", available: false, external: false },
  );
  a.providers.push(
    {
      provider: "ollama",
      configured: true,
      external: false,
      circuit: "closed",
      reachable: true,
      consecutive_failures: 0,
      retry_after_seconds: 0,
      routes: ["fast", "quality"],
    },
    {
      provider: "groq",
      configured: true,
      external: true,
      circuit: "half_open",
      reachable: true,
      consecutive_failures: 1,
      retry_after_seconds: 0,
      routes: ["external-fast"],
    },
    {
      provider: "gemini",
      configured: false,
      external: true,
      circuit: "closed",
      reachable: null,
      consecutive_failures: 0,
      retry_after_seconds: 0,
      routes: [],
    },
  );
  const day = new Date().toISOString().slice(0, 10);
  const row = (
    model: string,
    actor: "user" | "api_key" | "task",
    attempts: number,
    input: number,
    output: number,
  ) => ({
    day,
    model,
    actor_type: actor,
    attempts,
    succeeded: attempts - 1,
    failed: 1,
    fallback_attempts: 0,
    input_tokens: input,
    output_tokens: output,
    cost_nanousd: 0,
    succeeded_without_cost: attempts - 1,
    succeeded_without_usage: 0,
  });
  a.usage.push(
    row("fast", "user", 412, 1_204_330, 188_210),
    row("fast", "task", 96, 402_118, 61_009),
    row("quality", "task", 31, 220_904, 40_118),
    row("fast", "api_key", 58, 140_220, 21_503),
  );
}
