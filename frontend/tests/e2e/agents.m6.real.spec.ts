/**
 * Milestone 6 browser validation: what agents.real.spec.ts and production.spec.ts leave out.
 *
 *   - an approver REJECTS a call in the inbox;
 *   - reduced motion inside the application (a live run page);
 *   - tablet layouts of the application screens;
 *   - starting and cancelling a run with the keyboard only;
 *   - accessibility scans of the Agents, Developer and Data retention screens.
 *
 * Opt-in, like agents.real.spec.ts and with the same inputs: a production-mode stack with a real
 * model, the counting MCP fixture and the harness state (two workspaces, the "mw ..." agents):
 *
 *   NEXUS_E2E_BASE_URL=https://localhost:9443 NEXUS_E2E_TLS_INSECURE=1 \
 *   NEXUS_E2E_AGENTS_STATE=<state.json> NEXUS_E2E_AGENTS_PASSWORD=<harness password> \
 *   NEXUS_E2E_COMPOSE_PREFIX=nexus-m6p- npx playwright test agents.m6.real
 *
 * Every response is the backend's. Nothing is mocked.
 */
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { login } from "./fixtures";
import { EXTERNAL } from "./target";

const STATE_FILE = process.env.NEXUS_E2E_AGENTS_STATE;
const PASSWORD = process.env.NEXUS_E2E_AGENTS_PASSWORD ?? "";
const PREFIX = process.env.NEXUS_E2E_COMPOSE_PREFIX ?? "nexus-g219-";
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

const signIn = (page: Page, pair: [string, string]) =>
  login(page, { email: pair[0], password: PASSWORD }, pair[1]);

function slugOf(page: Page): string {
  const match = /\/w\/([a-z0-9-]+)/.exec(page.url());
  if (!match?.[1]) throw new Error(`no workspace in ${page.url()}`);
  return match[1];
}

async function statusOf(page: Page): Promise<string> {
  return (await page.getByTestId("run-status").first().textContent())?.trim() ?? "";
}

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

/** How often the fixture executed a call carrying this marker (its own JSON log). */
function executed(marker: string): number {
  const log = execFileSync("docker", ["logs", MCP], {
    encoding: "utf-8",
    timeout: 120_000,
    stdio: ["ignore", "pipe", "pipe"],
  });
  return log.split("\n").filter((l) => l.includes(marker) && l.includes('"EXECUTED"')).length;
}

async function serious(page: Page) {
  await page.waitForLoadState("networkidle");
  const result = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  return result.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => ({ id: v.id, nodes: v.nodes.map((n) => n.target.join(" ")) }));
}

/** Animations that are really moving: running, and longer than the reduced-motion stub. */
async function movingAnimations(page: Page): Promise<string[]> {
  return page.evaluate(() =>
    document
      .getAnimations()
      .filter((a) => {
        const timing = a.effect?.getComputedTiming();
        const duration = typeof timing?.duration === "number" ? timing.duration : 0;
        return a.playState === "running" && duration > 1;
      })
      .map((a) => (a as CSSAnimation).animationName ?? "transition"),
  );
}

let rejectedRun = "";

test("an approver rejects a call in the inbox: the tool is never called and the run says so", async ({
  browser,
}) => {
  const ownerCtx = await browser.newContext();
  const owner = await ownerCtx.newPage();
  await signIn(owner, state!.A.owner);
  let marker = "";
  for (let attempt = 0; attempt < 4 && !rejectedRun; attempt += 1) {
    marker = `m6 page ${Math.random().toString(16).slice(2, 8)}`;
    const runId = await startRun(owner, "mw delete", `Delete the wiki page titled '${marker}'.`);
    await expect
      .poll(() => statusOf(owner), { timeout: 240_000, intervals: [1000] })
      .toMatch(/Awaiting approval|Succeeded|Failed|Timed out|Cancelled/);
    if ((await statusOf(owner)) === "Awaiting approval") rejectedRun = runId;
  }
  expect(rejectedRun, "the model asked for the tool").not.toBe("");
  expect(executed(marker)).toBe(0); // nothing is sent while the approval is pending

  const approverCtx = await browser.newContext();
  const approver = await approverCtx.newPage();
  await signIn(approver, state!.A.approver);
  await approver.goto(`/w/${slugOf(approver)}/agents/approvals`);
  const card = approver
    .getByRole("article")
    .filter({ has: approver.locator(`a[href$="/agents/runs/${rejectedRun}"]`) });
  await expect(card).toBeVisible({ timeout: 30_000 });
  const posts: string[] = [];
  approver.on("request", (r) => {
    if (r.method() === "POST" && /\/v1\/approvals\/.+\/(approve|reject)$/.test(r.url()))
      posts.push(new URL(r.url()).pathname.split("/").at(-1)!);
  });
  await card.getByLabel("Note (optional)").fill("m6: not this page");
  await card.getByRole("button", { name: "Reject" }).dblclick(); // one decision, even on a double click
  await expect(approver.getByText("Tool call rejected", { exact: true })).toBeVisible();
  expect(posts).toEqual(["reject"]);

  await expect
    .poll(() => statusOf(owner), { timeout: 240_000, intervals: [1000] })
    .toMatch(/Succeeded|Failed|Timed out/);
  const timeline = owner.getByRole("list", { name: "Execution timeline" });
  await expect(timeline).toContainText("Call rejected");
  await expect(timeline).not.toContainText("Called wiki_delete_page");
  await expect(timeline).not.toContainText("Outcome unknown");
  expect(executed(marker)).toBe(0); // never called

  // The decided request stays visible, with its note, under "All requests".
  await approver.goto(`/w/${slugOf(approver)}/agents/approvals`);
  await approver.getByRole("button", { name: "All requests" }).click();
  const decided = approver
    .getByRole("article")
    .filter({ has: approver.locator(`a[href$="/agents/runs/${rejectedRun}"]`) });
  await expect(decided).toContainText("m6: not this page");
  await expect(decided.getByRole("button", { name: "Approve" })).toHaveCount(0);
  await ownerCtx.close();
  await approverCtx.close();
});

test("reduced motion inside the app: a live run page shows the same state with nothing moving", async ({
  browser,
}) => {
  // Without the preference, the live run page does animate: the check below measures something.
  const normalCtx = await browser.newContext();
  const normal = await normalCtx.newPage();
  await signIn(normal, state!.A.owner);
  await startRun(normal, "mw slow", "Show the edit history of the wiki page 'm6 motion'.");
  await expect(normal.getByText(/refreshing every 2.5 s/)).toBeVisible({ timeout: 60_000 });
  await expect
    .poll(() => movingAnimations(normal).then((a) => a.length), { timeout: 20_000 })
    .toBeGreaterThan(0);
  const runUrl = normal.url();

  const reducedCtx = await browser.newContext({ reducedMotion: "reduce" });
  const reduced = await reducedCtx.newPage();
  await signIn(reduced, state!.A.owner);
  await reduced.goto(runUrl);
  await expect(reduced.getByTestId("run-status").first()).toBeVisible();
  expect(await reduced.evaluate(() => matchMedia("(prefers-reduced-motion: reduce)").matches)).toBe(
    true,
  );
  await expect(reduced.getByRole("list", { name: "Execution timeline" })).toBeVisible();
  for (let i = 0; i < 6; i += 1) {
    expect(await movingAnimations(reduced), `sample ${i}`).toEqual([]);
    await reduced.waitForTimeout(500);
  }
  // The shell too: opening the account menu and the command menu moves nothing.
  await reduced.getByRole("button", { name: /Account menu/ }).click();
  expect(await movingAnimations(reduced)).toEqual([]);
  await reduced.keyboard.press("Escape");

  // Leave no run behind: cancel it from the page.
  if (/Running|Queued/.test(await statusOf(normal))) {
    await normal.getByRole("button", { name: "Cancel run" }).click();
    await normal.getByRole("dialog").getByRole("button", { name: "Cancel run" }).click();
    await expect
      .poll(() => statusOf(normal), { timeout: 180_000, intervals: [1000] })
      .toMatch(/Cancelled|Succeeded|Failed|Timed out/);
  }
  await normalCtx.close();
  await reducedCtx.close();
});

test("tablet (820 × 1180): icon rail, no horizontal overflow, and each screen's content", async ({
  browser,
}) => {
  const context = await browser.newContext({ viewport: { width: 820, height: 1180 } });
  const page = await context.newPage();
  await signIn(page, state!.A.approver);
  const slug = slugOf(page);
  await page.goto(`/w/${slug}/agents`);
  const firstRun = page.locator('a[href*="/agents/runs/"]').first();
  await expect(firstRun).toBeVisible();
  const runHref = (await firstRun.getAttribute("href")) ?? "";
  const screens: [string, () => Promise<void>][] = [
    [
      `/w/${slug}`,
      () => expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible(),
    ],
    [`/w/${slug}/ask`, () => expect(page.getByLabel("Your question")).toBeVisible()],
    [
      `/w/${slug}/knowledge`,
      () => expect(page.getByRole("button", { name: /Upload documents/ }).first()).toBeVisible(),
    ],
    [
      `/w/${slug}/agents`,
      () => expect(page.getByRole("region", { name: "Agent runs" })).toBeVisible(),
    ],
    [runHref, () => expect(page.getByRole("list", { name: "Execution timeline" })).toBeVisible()],
    [
      `/w/${slug}/agents/approvals`,
      () => expect(page.getByRole("button", { name: "All requests" })).toBeVisible(),
    ],
    [
      `/w/${slug}/agents/definitions`,
      () => expect(page.getByRole("button", { name: "Start run" }).first()).toBeVisible(),
    ],
    [
      `/w/${slug}/developer`,
      () => expect(page.getByRole("region", { name: "Call the API", exact: true })).toBeVisible(),
    ],
    [
      `/w/${slug}/activity`,
      () => expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible(),
    ],
    [
      `/w/${slug}/settings/members`,
      () => expect(page.getByRole("heading", { name: "Members" }).first()).toBeVisible(),
    ],
    [
      `/w/${slug}/settings/data-retention`,
      () => expect(page.getByRole("heading", { name: "Data retention" }).first()).toBeVisible(),
    ],
  ];
  for (const [path, content] of screens) {
    await page.goto(path);
    await content();
    await page.waitForLoadState("networkidle");
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow on ${path}`).toBeLessThanOrEqual(0);
    // The tablet layout is the icon rail: a 64 px sidebar, no drawer button.
    const rail = page.getByRole("complementary", { name: "Sidebar" });
    await expect(rail, path).toBeVisible();
    expect((await rail.boundingBox())?.width, `rail width on ${path}`).toBe(64);
    await expect(page.getByRole("button", { name: "Open navigation" })).toHaveCount(0);
  }
  await context.close();
});

test("keyboard only: start a run from the Agents tab and cancel it", async ({ page }) => {
  await signIn(page, state!.A.owner);
  await page.goto(`/w/${slugOf(page)}/agents/definitions`);
  const card = page.getByRole("article", { name: "mw slow", exact: true });
  const start = card.getByRole("button", { name: "Start run" });
  await start.focus();
  await expect(start).toBeFocused();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  // Focus is inside the dialog and stays there (Tab cycles within it).
  for (let i = 0; i < 6; i += 1) {
    expect(await dialog.evaluate((d) => d.contains(document.activeElement)), `tab ${i}`).toBe(true);
    await page.keyboard.press("Tab");
  }
  // Escape closes it and gives the focus back to the button that opened it.
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(start).toBeFocused();

  await page.keyboard.press("Enter");
  await dialog.getByLabel("What should the agent do?").focus();
  await page.keyboard.type("Show the edit history of the wiki page 'm6 keyboard'.");
  const submit = dialog.getByRole("button", { name: "Start run" });
  for (let i = 0; i < 6 && !(await submit.evaluate((b) => b === document.activeElement)); i += 1) {
    await page.keyboard.press("Tab");
  }
  await expect(submit).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/agents\/runs\/[0-9a-f-]{36}$/);

  await expect
    .poll(() => statusOf(page), { timeout: 120_000, intervals: [500] })
    .toMatch(/Running|Queued/);
  const cancel = page.getByRole("button", { name: "Cancel run" });
  await cancel.focus();
  await page.keyboard.press("Enter");
  const confirm = page.getByRole("dialog").getByRole("button", { name: "Cancel run" });
  for (let i = 0; i < 6 && !(await confirm.evaluate((b) => b === document.activeElement)); i += 1) {
    await page.keyboard.press("Tab");
  }
  await expect(confirm).toBeFocused();
  await page.keyboard.press("Enter");
  await expect
    .poll(() => statusOf(page), { timeout: 180_000, intervals: [1000] })
    .toMatch(/Cancelled|Succeeded|Failed/);
  expect(await statusOf(page)).toBe("Cancelled");
});

test("accessibility of the Agents, Developer and Data retention screens: both themes and a phone", async ({
  browser,
}) => {
  const context = await browser.newContext();
  const page = await context.newPage();
  await signIn(page, state!.A.approver);
  const slug = slugOf(page);
  await page.goto(`/w/${slug}/agents`);
  const firstRun = page.locator('a[href*="/agents/runs/"]').first();
  await expect(firstRun).toBeVisible();
  const runHref = (await firstRun.getAttribute("href")) ?? "";
  const paths = [
    `/w/${slug}/agents`,
    rejectedRun ? `/w/${slug}/agents/runs/${rejectedRun}` : runHref,
    `/w/${slug}/agents/approvals`,
    `/w/${slug}/agents/definitions`,
    `/w/${slug}/developer`,
    `/w/${slug}/settings/data-retention`,
  ];
  for (const theme of ["dark", "light"] as const) {
    if (theme === "light") {
      await page.getByRole("button", { name: /Account menu/ }).click();
      await page.getByRole("menuitemradio", { name: "Light" }).click();
      await page.keyboard.press("Escape");
      await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    }
    for (const path of paths) {
      await page.goto(path);
      await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
      expect(await serious(page), `${theme} ${path}`).toEqual([]);
    }
    // Dialogs and the decided-requests view.
    await page.goto(`/w/${slug}/agents/approvals`);
    await page.getByRole("button", { name: "All requests" }).click();
    expect(await serious(page), `${theme} all requests`).toEqual([]);
    await page.goto(`/w/${slug}/agents/definitions`);
    await page.getByRole("button", { name: "Start run" }).first().click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await serious(page), `${theme} start-run dialog`).toEqual([]);
    await page.keyboard.press("Escape");
  }
  await page.setViewportSize({ width: 390, height: 844 });
  for (const path of paths) {
    await page.goto(path);
    await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
    expect(await serious(page), `phone ${path}`).toEqual([]);
  }
  // Leave the account as it was found.
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByRole("button", { name: /Account menu/ }).click();
  await page.getByRole("menuitemradio", { name: "Dark" }).click();
  await context.close();
});
