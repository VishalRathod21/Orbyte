/**
 * In-memory model of the agent, run, approval, tool, provider-health and admin-overview endpoints,
 * following the backend's rules (backend/src/nexus/modules/agents, approvals, tools, gateway,
 * admin):
 * - runs are listed newest first with an opaque cursor; without `agents:manage` a caller sees only
 *   their own runs, and someone else's run is a 404;
 * - events are returned after `after` (exclusive), at most `limit`, together with the run;
 * - cancel: queued / awaiting_approval runs end as `cancelled` at once (a pending approval is
 *   cancelled with them); a running run gets `cancel_requested`; a finished run is returned as is;
 * - approve / reject: `approvals:decide`; a decided request is 409 approval_already_decided, an
 *   expired one 409 approval_expired; the requester can't decide their own request (403
 *   approval_self_decision, approvals/service.py); approving moves the run back
 *   to `running`, rejecting records `tool_refused` and lets the run continue;
 * - usage: GET /v1/llm/usage returns the seeded rows (`billing:read`);
 * - start: `agents:run` plus `documents:read` and `chat:use`; input 1..2000 characters; a disabled
 *   agent is 409; the same Idempotency-Key returns the same run.
 */
import type {
  AgentOut,
  AgentRunEvent,
  AgentRunOut,
  ApprovalOut,
  ProviderOut,
  ToolOut,
  ToolServerOut,
  UsageSummary,
} from "@/api/types";
import type { Reply } from "./fakeDocuments";

export interface AgentCaller {
  tenantId: string;
  userId: string;
  permissions: readonly string[];
}

type Stored<T> = T & { tenantId: string };

function problem(status: number, detail = "Error", code?: string): Reply {
  return {
    status,
    body: { type: "about:blank", title: "Error", status, detail, ...(code ? { code } : {}) },
  };
}

/** Another member of the workspace (approval requests in fixtures come from them). */
export const OTHER_USER = "88888888-0000-4000-8000-000000000008";

const iso = (msAgo: number) => new Date(Date.now() - msAgo).toISOString();

export class FakeAgents {
  #counter = 0;
  agents: Array<Stored<AgentOut>> = [];
  runs: Array<Stored<AgentRunOut>> = [];
  events = new Map<string, AgentRunEvent[]>();
  approvals: Array<Stored<ApprovalOut>> = [];
  tools: Array<Stored<ToolOut>> = [];
  servers: ToolServerOut[] = [];
  providers: ProviderOut[] = [];
  /** Rows for GET /v1/llm/usage (`billing:read`). */
  usage: UsageSummary["items"] = [];
  templates = ["rag_qa", "tool_loop"];
  idempotency = new Map<string, string>();
  /** Extra body for GET /v1/admin/overview (counts the fakes don't model). */
  overviewExtras: Record<string, unknown> = {};

  #id(prefix: string): string {
    this.#counter += 1;
    return `${prefix}000000-0000-4000-8000-${this.#counter.toString().padStart(12, "0")}`;
  }

  seedAgent(tenantId: string, patch: Partial<AgentOut> = {}): AgentOut {
    const now = iso(86_400_000);
    const agent: Stored<AgentOut> = {
      tenantId,
      id: this.#id("a"),
      name: "Policy assistant",
      description: "",
      template: "rag_qa",
      config: { max_steps: 8, sources: 5 },
      enabled: true,
      version: 1,
      created_by: "99999999-0000-4000-8000-000000000009",
      created_at: now,
      updated_at: now,
      ...patch,
    };
    this.agents.push(agent);
    return agent;
  }

  seedRun(
    tenantId: string,
    agent: AgentOut,
    patch: Partial<AgentRunOut> = {},
    events: Array<{ type: string; payload?: Record<string, unknown>; msAfterStart?: number }> = [],
  ): AgentRunOut {
    const created = patch.created_at ?? iso(60_000);
    const run: Stored<AgentRunOut> = {
      tenantId,
      id: this.#id("r"),
      agent_id: agent.id,
      agent_version: agent.version,
      input: "What is our data retention period?",
      status: "queued",
      cancel_requested: false,
      created_at: created,
      created_by: "99999999-0000-4000-8000-000000000009",
      started_at: null,
      finished_at: null,
      deadline_at: null,
      error_code: null,
      output: null,
      step_count: 0,
      tool_calls: 0,
      ...patch,
    };
    this.runs.unshift(run);
    const start = Date.parse(run.started_at ?? created);
    this.events.set(
      run.id,
      events.map((e, i) => ({
        seq: i + 1,
        type: e.type,
        payload: e.payload ?? {},
        created_at: new Date(start + (e.msAfterStart ?? i * 900)).toISOString(),
      })),
    );
    return run;
  }

  addEvent(runId: string, type: string, payload: Record<string, unknown> = {}): void {
    const list = this.events.get(runId) ?? [];
    list.push({ seq: list.length + 1, type, payload, created_at: new Date().toISOString() });
    this.events.set(runId, list);
  }

  seedApproval(tenantId: string, run: AgentRunOut, patch: Partial<ApprovalOut> = {}): ApprovalOut {
    const agent = this.agents.find((a) => a.id === run.agent_id);
    const approval: Stored<ApprovalOut> = {
      tenantId,
      id: this.#id("p"),
      agent_id: run.agent_id,
      agent_name: agent?.name ?? "Agent",
      run_id: run.id,
      run_input: run.input,
      run_url: `/v1/agent-runs/${run.id}`,
      tool_id: "t-1",
      tool: "tickets.create",
      server: "helpdesk",
      server_tool: "create_ticket",
      arguments: { title: "Review vendor access", priority: "high" },
      arguments_sha256: "9f2c1d0b7a6e5f4c3b2a19087f6e5d4c3b2a1908",
      status: "pending",
      executed: false,
      outcome: null,
      note: null,
      requested_at: iso(120_000),
      requested_by: OTHER_USER,
      expires_at: new Date(Date.now() + 14 * 60_000).toISOString(),
      decided_at: null,
      decided_by: null,
      ...patch,
    };
    this.approvals.unshift(approval);
    return approval;
  }

  #visibleRun(caller: AgentCaller, id: string): Stored<AgentRunOut> | undefined {
    const manage = caller.permissions.includes("agents:manage");
    return this.runs.find(
      (r) =>
        r.id === id && r.tenantId === caller.tenantId && (manage || r.created_by === caller.userId),
    );
  }

  #out<T extends { tenantId: string }>(row: T): Omit<T, "tenantId"> {
    const { tenantId: _t, ...rest } = row;
    void _t;
    return rest;
  }

  /** Returns null when the path is not one of these routes. */
  handle(
    method: string,
    pathname: string,
    query: URLSearchParams,
    body: Record<string, unknown>,
    headers: Headers,
    caller: AgentCaller,
  ): Reply | null {
    const can = (p: string) => caller.permissions.includes(p);
    const t = caller.tenantId;

    if (pathname === "/v1/agents" && method === "GET") {
      if (!can("agents:read")) return problem(403);
      return {
        status: 200,
        body: {
          items: this.agents.filter((a) => a.tenantId === t).map((a) => this.#out(a)),
          templates: this.templates,
        },
      };
    }

    const start = /^\/v1\/agents\/([^/]+)\/runs$/.exec(pathname);
    if (start?.[1] && method === "POST") {
      if (!can("agents:run") || !can("documents:read") || !can("chat:use")) return problem(403);
      const agent = this.agents.find((a) => a.id === start[1] && a.tenantId === t);
      if (!agent) return problem(404);
      if (!agent.enabled) return problem(409, "The agent is disabled.", "agent_disabled");
      const input = typeof body.input === "string" ? body.input : "";
      if (!input.trim() || input.length > 2000) return problem(422, "Invalid input");
      const key = headers.get("idempotency-key");
      const earlier = key ? this.idempotency.get(`${t}:${key}`) : undefined;
      const existing = earlier ? this.runs.find((r) => r.id === earlier) : undefined;
      if (existing) return { status: 202, body: this.#out(existing) };
      const run = this.seedRun(t, agent, {
        input,
        created_at: new Date().toISOString(),
        created_by: caller.userId,
      });
      if (key) this.idempotency.set(`${t}:${key}`, run.id);
      return { status: 202, body: this.#out(run as Stored<AgentRunOut>) };
    }

    if (pathname === "/v1/agent-runs" && method === "GET") {
      if (!can("agents:read")) return problem(403);
      const manage = can("agents:manage");
      const all = this.runs.filter(
        (r) => r.tenantId === t && (manage || r.created_by === caller.userId),
      );
      const limit = Number(query.get("limit") ?? 25);
      const offset = Number(query.get("cursor") ?? 0);
      const page = all.slice(offset, offset + limit);
      const next = offset + limit < all.length ? String(offset + limit) : null;
      return { status: 200, body: { items: page.map((r) => this.#out(r)), next_cursor: next } };
    }

    const runMatch = /^\/v1\/agent-runs\/([^/]+)(\/events|\/cancel)?$/.exec(pathname);
    if (runMatch?.[1]) {
      if (!can("agents:read")) return problem(403);
      const run = this.#visibleRun(caller, runMatch[1]);
      if (!run) return problem(404);
      if (!runMatch[2] && method === "GET") return { status: 200, body: this.#out(run) };
      if (runMatch[2] === "/events" && method === "GET") {
        const after = Number(query.get("after") ?? 0);
        const limit = Number(query.get("limit") ?? 200);
        const events = (this.events.get(run.id) ?? []).filter((e) => e.seq > after).slice(0, limit);
        return { status: 200, body: { run: this.#out(run), events } };
      }
      if (runMatch[2] === "/cancel" && method === "POST") {
        if (run.status === "queued" || run.status === "awaiting_approval") {
          for (const a of this.approvals) {
            if (a.run_id === run.id && a.status === "pending") a.status = "cancelled";
          }
          run.status = "cancelled";
          run.finished_at = new Date().toISOString();
          this.addEvent(run.id, "finished", {
            status: "cancelled",
            error_code: null,
            steps: run.step_count,
          });
        } else if (run.status === "running") {
          run.cancel_requested = true;
        }
        return { status: 200, body: this.#out(run) };
      }
    }

    if (pathname === "/v1/approvals" && method === "GET") {
      if (!can("approvals:decide")) return problem(403);
      const status = query.get("status");
      return {
        status: 200,
        body: {
          items: this.approvals
            .filter((a) => a.tenantId === t && (!status || a.status === status))
            .map((a) => this.#out(a)),
        },
      };
    }

    // GET /v1/approvals/{id}: `approvals:decide`, this workspace only (Milestone 2.2: `outcome`).
    const one = /^\/v1\/approvals\/([^/]+)$/.exec(pathname);
    if (one?.[1] && method === "GET") {
      if (!can("approvals:decide")) return problem(403);
      const approval = this.approvals.find((a) => a.id === one[1] && a.tenantId === t);
      return approval ? { status: 200, body: this.#out(approval) } : problem(404);
    }

    const decide = /^\/v1\/approvals\/([^/]+)\/(approve|reject)$/.exec(pathname);
    if (decide?.[1] && method === "POST") {
      if (!can("approvals:decide")) return problem(403);
      const approval = this.approvals.find((a) => a.id === decide[1] && a.tenantId === t);
      if (!approval) return problem(404);
      if (approval.status !== "pending") {
        return problem(409, "The request was already decided.", "approval_already_decided");
      }
      if (Date.parse(approval.expires_at) <= Date.now()) {
        approval.status = "expired";
        return problem(409, "The request expired.", "approval_expired");
      }
      if (approval.requested_by === caller.userId) {
        return problem(403, "You can't decide your own request.", "approval_self_decision");
      }
      const approve = decide[2] === "approve";
      approval.status = approve ? "approved" : "rejected";
      approval.decided_at = new Date().toISOString();
      approval.decided_by = caller.userId;
      approval.note = typeof body.note === "string" ? body.note : null;
      const run = this.runs.find((r) => r.id === approval.run_id);
      if (run && run.status === "awaiting_approval") {
        run.status = "running";
        // approvals/service.py records the decision on the run.
        this.addEvent(run.id, "approval_decided", {
          approval_id: approval.id,
          decision: approve ? "approved" : "rejected",
        });
        if (!approve)
          this.addEvent(run.id, "tool_refused", {
            tool: approval.tool,
            reason: "approval_rejected",
          });
      }
      return { status: 200, body: this.#out(approval) };
    }

    if (pathname === "/v1/tools" && method === "GET") {
      if (!can("agents:read")) return problem(403);
      return {
        status: 200,
        body: { items: this.tools.filter((x) => x.tenantId === t).map((x) => this.#out(x)) },
      };
    }
    if (pathname === "/v1/tools/servers" && method === "GET") {
      if (!can("agents:read")) return problem(403);
      return { status: 200, body: { items: this.servers } };
    }
    if (pathname === "/v1/llm/providers" && method === "GET") {
      if (!can("observability:read")) return problem(403);
      return { status: 200, body: { items: this.providers } };
    }
    if (pathname === "/v1/llm/usage" && method === "GET") {
      if (!can("billing:read")) return problem(403);
      return { status: 200, body: { days: Number(query.get("days") ?? 30), items: this.usage } };
    }
    if (pathname === "/v1/admin/overview" && method === "GET") {
      if (!can("tenant:update")) return problem(403);
      const runs: Record<string, number> = {};
      for (const r of this.runs.filter((x) => x.tenantId === t))
        runs[r.status] = (runs[r.status] ?? 0) + 1;
      const tools = this.tools.filter((x) => x.tenantId === t);
      return {
        status: 200,
        body: {
          members: { total: 1, by_role: { owner: 1 } },
          documents: { by_status: {}, by_trust: {} },
          agents: {
            total: this.agents.filter((a) => a.tenantId === t).length,
            enabled: this.agents.filter((a) => a.tenantId === t && a.enabled).length,
            runs_last_30_days: runs,
            pending_approvals: this.approvals.filter(
              (a) =>
                a.tenantId === t && a.status === "pending" && Date.parse(a.expires_at) > Date.now(),
            ).length,
          },
          tools: {
            total: tools.length,
            enabled: tools.filter((x) => x.enabled).length,
            requires_approval: tools.filter((x) => x.requires_approval).length,
          },
          evaluations: { datasets: 0, last_pass_rate: null },
          usage_last_30_days: this.usage,
          policies: {},
          ...this.overviewExtras,
        },
      };
    }
    return null;
  }
}
