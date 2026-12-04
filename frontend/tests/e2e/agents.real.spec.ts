/**
 * Agents, approvals and tool outcomes in the browser against a REAL stack (Milestone 3).
 *
 * Opt-in: needs the production-mode pilot stack (nexus-g219: real model, two agent-workers, the
 * dedicated agent-resume-worker, the counting MCP test server) and the harness state with its two
 * workspaces' accounts and agents:
 *
 *   NEXUS_E2E_BASE_URL=https://localhost:8443 NEXUS_E2E_TLS_INSECURE=1 \
 *   NEXUS_E2E_AGENTS_STATE=<scratchpad>/mw/state.json NEXUS_E2E_AGENTS_PASSWORD=<harness password> \n *   npx playwright test agents.real
 *
 * Worker restarts and kills are real `docker` commands against the stack's containers
 * (NEXUS_E2E_COMPOSE_PREFIX, default "nexus-g219-"). Nothing here uses the preview fixtures or
 * the fake backend: every response is the backend's.
 */
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { login } from "./fixtures";
import { EXTERNAL } from "./target";

const STATE_FILE = process.env.NEXUS_E2E_AGENTS_STATE;
/** The harness's test-account password (its scenarios.py), passed in, never stored here. */
const PASSWORD = process.env.NEXUS_E2E_AGENTS_PASSWORD ?? "";
const PREFIX = process.env.NEXUS_E2E_COMPOSE_PREFIX ?? "nexus-g219-";
const RESUME_WORKER = `${PREFIX}agent-resume-worker-1`;
const MCP = `${PREFIX}mcp-wiki-1`;

interface Workspace {
  owner: [string, string]; // [email, workspace slug]
  approver: [string, string];
}
const state = STATE_FILE
  ? (JSON.parse(readFileSync(STATE_FILE, "utf-8")) as { A: Workspace; B: Workspace })
  : null;

test.describe.configure({ mode: "serial" });
test.skip(
  !EXTERNAL || !state || !PASSWORD,
  "real-stack only: set NEXUS_E2E_BASE_URL, NEXUS_E2E_AGENTS_STATE and NEXUS_E2E_AGENTS_PASSWORD",
);
test.setTimeout(8 * 60_000);

const account = (pair: [string, string]) => ({ email: pair[0], password: PASSWORD });
const signIn = (page: Page, pair: [string, string]) => login(page, account(pair), pair[1]);

function docker(...args: string[]): string {
  // stderr is captured, not echoed (the MCP test server logs dropped connections there).
  return execFileSync("docker", args, {
    encoding: "utf-8",
    timeout: 240_000,
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function waitHealthy(container: string) {
  const end = Date.now() + 180_000;
  while (Date.now() < end) {
    if (docker("inspect", "-f", "{{.State.Health.Status}}", container).trim() === "healthy") return;
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 2000); // sync 2 s pause
  }
  throw new Error(`${container} did not become healthy`);
}

function slugOf(page: Page): string {
  const match = /\/w\/([a-z0-9-]+)/.exec(page.url());
  if (!match?.[1]) throw new Error(`no workspace in ${page.url()}`);
  return match[1];
}

/** Start a run of the named agent from the Agents tab; returns the run id. */
async function startRun(page: Page, agentName: string, input: string): Promise<string> {
  await page.goto(`/w/${slugOf(page)}/agents/definitions`);
  const card = page.getByRole("article", { name: agentName, exact: true });
  await card.getByRole("button", { name: "Start run" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("What should the agent do?").fill(input);
  await dialog.getByRole("button", { name: "Start run" }).click();
  await expect(page).toHaveURL(/\/agents\/runs\/[0-9a-f-]{36}$/);
  return page.url().split("/").at(-1)!;
}

async function statusOf(page: Page): Promise<string> {
  return (await page.getByTestId("run-status").first().textContent())?.trim() ?? "";
}

/** A delete-style run paused at its approval (the small model sometimes answers instead). */
async function pausedRun(
  page: Page,
  agentName: string,
): Promise<{ runId: string; marker: string }> {
  for (let attempt = 0; attempt < 4; attempt += 1) {
    const marker = `m3 page ${Math.random().toString(16).slice(2, 8)}`;
    const runId = await startRun(page, agentName, `Delete the wiki page titled '${marker}'.`);
    await expect
      .poll(() => statusOf(page), { timeout: 180_000, intervals: [1000] })
      .toMatch(/Awaiting approval|Succeeded|Failed|Timed out|Cancelled/);
    if ((await statusOf(page)) === "Awaiting approval") return { runId, marker };
  }
  throw new Error("the model never asked for the tool");
}

async function approveInInbox(page: Page, runId: string) {
  await page.goto(`/w/${slugOf(page)}/agents/approvals`);
  const card = page
    .getByRole("article")
    .filter({ has: page.locator(`a[href$="/agents/runs/${runId}"]`) });
  await expect(card).toBeVisible({ timeout: 30_000 });
  const posts: string[] = [];
  page.on("request", (r) => {
    if (r.method() === "POST" && /\/v1\/approvals\/.+\/approve$/.test(r.url())) posts.push(r.url());
  });
  // A double click must send one decision (the button is disabled while pending).
  await card.getByRole("button", { name: "Approve" }).dblclick();
  await expect(page.getByText("Tool call approved", { exact: true })).toBeVisible();
  expect(posts).toHaveLength(1);
}

function mcpCalls(marker: string): { calls: number; executed: number; clients: string[] } {
  const lines = docker("logs", MCP)
    .split("\n")
    .filter((l) => l.includes(marker));
  const parsed = lines.flatMap((l) => {
    try {
      return [JSON.parse(l) as { event: string; client?: string }];
    } catch {
      return [];
    }
  });
  return {
    calls: parsed.filter((e) => e.event === "tools/call").length,
    executed: parsed.filter((e) => e.event === "EXECUTED").length,
    clients: parsed.filter((e) => e.event === "tools/call").map((e) => e.client ?? ""),
  };
}

function ipsOf(container: string): string[] {
  return docker(
    "inspect",
    "-f",
    "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
    container,
  )
    .trim()
    .split(/\s+/);
}

test("a run pauses for approval; an approver approves it in the inbox; the resume worker executes it once; the timeline shows it", async ({
  browser,
}) => {
  const ownerCtx = await browser.newContext();
  const owner = await ownerCtx.newPage();
  await signIn(owner, state!.A.owner);
  const { runId, marker } = await pausedRun(owner, "mw delete");
  // The requester cannot decide their own run's request.
  await expect(owner.getByText("comes from your own run")).toBeVisible();
  await expect(owner.getByRole("button", { name: "Approve" })).toHaveCount(0);

  const approverCtx = await browser.newContext();
  const approver = await approverCtx.newPage();
  await signIn(approver, state!.A.approver);
  await approveInInbox(approver, runId);

  await expect
    .poll(() => statusOf(owner), { timeout: 240_000, intervals: [1000] })
    .toMatch(/Succeeded|Failed|Timed out/);
  expect(await statusOf(owner)).toBe("Succeeded");
  const timeline = owner.getByRole("list", { name: "Execution timeline" });
  await expect(timeline).toContainText("Waiting for approval to call wiki_delete_page");
  await expect(timeline).toContainText("Call approved");
  await expect(timeline).toContainText("Called wiki_delete_page");
  await expect(timeline).toContainText("Run succeeded");
  // The call ran exactly once, from the dedicated agent-resume-worker.
  const seen = mcpCalls(marker);
  expect(seen.executed).toBe(1);
  expect(seen.calls).toBe(1);
  expect(ipsOf(RESUME_WORKER)).toContain(seen.clients[0]);
  // The approver sees the recorded outcome on the run.
  await approver.goto(`/w/${slugOf(approver)}/agents/runs/${runId}`);
  const calls = approver.getByRole("region", { name: "Approved tool calls" });
  await expect(calls.getByText("Succeeded")).toBeVisible({ timeout: 30_000 });
  await ownerCtx.close();
  await approverCtx.close();
});

test("a run waiting for approval survives a restart of every agent worker", async ({ browser }) => {
  const ownerCtx = await browser.newContext();
  const owner = await ownerCtx.newPage();
  await signIn(owner, state!.A.owner);
  const { runId, marker } = await pausedRun(owner, "mw delete");
  for (const name of [RESUME_WORKER, `${PREFIX}agent-worker-1`, `${PREFIX}agent-worker-2`]) {
    docker("restart", name);
  }
  for (const name of [RESUME_WORKER, `${PREFIX}agent-worker-1`, `${PREFIX}agent-worker-2`]) {
    waitHealthy(name);
  }
  await owner.reload();
  expect(await statusOf(owner)).toBe("Awaiting approval"); // still waiting, nothing lost

  const approverCtx = await browser.newContext();
  const approver = await approverCtx.newPage();
  await signIn(approver, state!.A.approver);
  await approveInInbox(approver, runId);
  await expect
    .poll(() => statusOf(owner), { timeout: 240_000, intervals: [1000] })
    .toBe("Succeeded");
  expect(mcpCalls(marker).executed).toBe(1);
  await ownerCtx.close();
  await approverCtx.close();
});

test("a resume worker killed during the approved call: the outcome is shown as unknown, never as refused or succeeded", async ({
  browser,
}) => {
  const ownerCtx = await browser.newContext();
  const owner = await ownerCtx.newPage();
  await signIn(owner, state!.A.owner);
  const { runId, marker } = await pausedRun(owner, "mw slow delete");

  const approverCtx = await browser.newContext();
  const approver = await approverCtx.newPage();
  await signIn(approver, state!.A.approver);
  await approveInInbox(approver, runId);
  // Kill the resume worker while the slow call is in flight (the server acts; no answer arrives).
  await expect.poll(() => mcpCalls(marker).calls, { timeout: 120_000, intervals: [200] }).toBe(1);
  docker("kill", RESUME_WORKER);
  docker("start", RESUME_WORKER);
  waitHealthy(RESUME_WORKER);

  await expect
    .poll(() => statusOf(owner), { timeout: 240_000, intervals: [1000] })
    .toMatch(/Succeeded|Failed|Timed out/);
  const timeline = owner.getByRole("list", { name: "Execution timeline" });
  await expect(timeline).toContainText("Outcome unknown: wiki_slow_delete");
  await expect(timeline).toContainText("Check the target system.");
  await expect(timeline).not.toContainText("Refused wiki_slow_delete");
  expect(mcpCalls(marker).executed).toBe(1); // it really ran, once, and was not sent again

  await approver.goto(`/w/${slugOf(approver)}/agents/runs/${runId}`);
  const calls = approver.getByRole("region", { name: "Approved tool calls" });
  await expect(calls.getByText("Outcome unknown")).toBeVisible({ timeout: 30_000 });
  await expect(calls).not.toContainText(/Succeeded|Not executed/);
  await approver.goto(`/w/${slugOf(approver)}/agents/approvals`);
  await approver.getByRole("button", { name: "All requests" }).click();
  const card = approver
    .getByRole("article")
    .filter({ has: approver.locator(`a[href$="/agents/runs/${runId}"]`) });
  await expect(card.getByText("Outcome unknown")).toBeVisible();
  await ownerCtx.close();
  await approverCtx.close();
});

test("cancelling a running run from its page", async ({ page }) => {
  await signIn(page, state!.A.owner);
  const runId = await startRun(
    page,
    "mw slow",
    "Show the edit history of the wiki page 'm3 cancel'.",
  );
  await expect
    .poll(() => statusOf(page), { timeout: 120_000, intervals: [500] })
    .toMatch(/Running|Queued|Awaiting approval/);
  await page.getByRole("button", { name: "Cancel run" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Cancel run" }).click();
  await expect
    .poll(() => statusOf(page), { timeout: 180_000, intervals: [1000] })
    .toMatch(/Cancelled|Succeeded|Failed/);
  expect(await statusOf(page)).toBe("Cancelled");
  expect(runId).toMatch(/^[0-9a-f-]{36}$/);
});

test("another workspace never sees the run, its approvals or its events", async ({ browser }) => {
  const aCtx = await browser.newContext();
  const a = await aCtx.newPage();
  await signIn(a, state!.A.owner);
  await a.goto(`/w/${slugOf(a)}/agents`);
  const firstRun = a.locator('a[href*="/agents/runs/"]').first();
  const href = (await firstRun.getAttribute("href")) ?? "";
  const runId = href.split("/").at(-1) ?? "";
  expect(runId).toMatch(/^[0-9a-f-]{36}$/);

  const bCtx = await browser.newContext();
  const b = await bCtx.newPage();
  await signIn(b, state!.B.owner);
  await b.goto(`/w/${slugOf(b)}/agents/runs/${runId}`);
  // The page's own GET /v1/agent-runs/{id} is refused for B (404): nothing of A's run shows.
  await expect(b.getByRole("heading", { name: "Run not found" })).toBeVisible();
  await b.goto(`/w/${slugOf(b)}/agents/approvals`);
  await expect(b.locator(`a[href$="/agents/runs/${runId}"]`)).toHaveCount(0);
  await aCtx.close();
  await bCtx.close();
});

test("leaving a live run's page stops its polling", async ({ page }) => {
  await signIn(page, state!.A.owner);
  await startRun(page, "mw slow", "Show the edit history of the wiki page 'm3 polling'.");
  await expect(page.getByText(/refreshing every 2.5 s/)).toBeVisible({ timeout: 60_000 });
  const polled: string[] = [];
  page.on("request", (r) => {
    if (/\/v1\/agent-runs\/[^/]+\/events/.test(r.url())) polled.push(r.url());
  });
  await page.getByRole("link", { name: "Overview" }).first().click();
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
  polled.length = 0;
  await page.waitForTimeout(7_000);
  expect(polled).toEqual([]);
});

test("the Developer console and the Overview operations band read the real APIs", async ({
  page,
}) => {
  const problems: string[] = [];
  page.on("response", (r) => {
    if (r.url().includes("/v1/") && r.status() >= 500) problems.push(`${r.status()} ${r.url()}`);
  });
  await signIn(page, state!.A.owner);
  // Overview: the operations band (GET /v1/admin/overview, which returned 500 before the fix).
  await expect(page.getByRole("region", { name: "Workspace operations" })).toBeVisible();
  await page.goto(`/w/${slugOf(page)}/developer`);
  for (const title of ["Call the API", "Models", "Provider health", "Usage"]) {
    await expect(page.getByRole("region", { name: title, exact: true }).first()).toBeVisible();
  }
  const models = page.getByRole("region", { name: "Models" });
  await expect(models).toContainText("local"); // the pilot's configured local alias
  const health = page.getByRole("region", { name: "Provider health" });
  await expect(health).toContainText(/ollama/i);
  const tools = page.getByRole("region", { name: "Tools and MCP servers" });
  await expect(tools).toContainText("wiki");
  await expect(page.getByText("Couldn't load", { exact: false })).toHaveCount(0);
  expect(problems).toEqual([]);
});

test("the new screens fit a phone: no horizontal overflow", async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const page = await context.newPage();
  await signIn(page, state!.A.approver);
  const slug = slugOf(page);
  await page.goto(`/w/${slug}/agents`);
  const firstRun = page.locator('a[href*="/agents/runs/"]').first();
  await expect(firstRun).toBeVisible();
  const runHref = (await firstRun.getAttribute("href")) ?? "";
  for (const path of [
    `/w/${slug}/agents`,
    runHref,
    `/w/${slug}/agents/approvals`,
    `/w/${slug}/agents/definitions`,
    `/w/${slug}/developer`,
  ]) {
    await page.goto(path);
    await page.waitForLoadState("networkidle");
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, path).toBeLessThanOrEqual(0);
  }
  await context.close();
});
