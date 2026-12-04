/**
 * G2.19: the production build behind the production web server (nginx, TLS, Secure cookies,
 * Content-Security-Policy), against the real API. These tests only run when NEXUS_E2E_BASE_URL
 * points at such a deployment (tests/e2e/target.ts); nothing is mocked.
 *
 * With NEXUS_E2E_REAL_MODEL=1 the answer model is a real local model. The journey then records
 * which answer state each question produced, but never asserts on the wording or quality of an
 * answer: model quality is not what this suite validates.
 */
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { accept, invite, login, memberOfMany, PASSWORD, signupOwner } from "./fixtures";
import { apiContext, BASE, COOKIES, DEV_HOOKS, EXTERNAL, REAL_MODEL, SECURE } from "./target";

const SHOTS = process.env.NEXUS_E2E_SCREENSHOTS;
const NEW_PASSWORD = "a brand new passphrase for g219";
const MANUAL = [
  "# Larkspur depot field manual",
  "",
  "The Larkspur depot opens at 07:30 on weekdays and closes at 18:00.",
  "Forklift certification must be renewed every 18 months.",
  "Visitors must sign in at the north gate and wear a yellow badge.",
  "",
].join("\n");
const RELEVANT = "When does the Larkspur depot open on weekdays?";
const UNRELATED = "What is the boiling point of tungsten?";

test.skip(!EXTERNAL, "production web server only: set NEXUS_E2E_BASE_URL");

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png` });
}

/** Everything a healthy page must not produce: console errors, CSP violations, failed requests. */
function watch(context: BrowserContext) {
  const problems: string[] = [];
  const allowed: RegExp[] = [];
  const track = (page: Page) => {
    page.on("console", (message) => {
      if (message.type() !== "error") return;
      const text = message.text();
      if (allowed.some((pattern) => pattern.test(text))) return;
      problems.push(`console: ${text}`);
    });
    page.on("pageerror", (error) => problems.push(`pageerror: ${error.message}`));
    page.on("requestfailed", (request) => {
      const reason = request.failure()?.errorText ?? "";
      // A navigation or a cancelled query. Chromium and Firefox name the same event differently.
      if (reason.includes("ERR_ABORTED") || reason.includes("NS_BINDING_ABORTED")) return;
      problems.push(
        `requestfailed: ${request.method()} ${new URL(request.url()).pathname} ${reason}`,
      );
    });
    page.on("response", (response) => {
      const path = new URL(response.url()).pathname;
      if (response.status() >= 500) problems.push(`http ${response.status()}: ${path}`);
      if (response.status() === 404 && !path.startsWith("/v1/")) problems.push(`http 404: ${path}`);
      // An API path answered with the app's HTML means the web server doesn't proxy it.
      const html = (response.headers()["content-type"] ?? "").includes("text/html");
      if (
        html &&
        (path.startsWith("/v1/") || path === "/readyz" || path.startsWith("/.well-known/"))
      )
        problems.push(`API path served as HTML: ${path}`);
    });
  };
  context.pages().forEach(track);
  context.on("page", track);
  return {
    problems,
    /** Expected browser console lines for a step (e.g. the 401 of a deliberately wrong password). */
    allow: (...patterns: RegExp[]) => allowed.push(...patterns),
  };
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

async function ask(page: Page, question: string) {
  await page.getByLabel("Your question").fill(question);
  await page.getByLabel("Your question").press("Enter");
  return page.getByRole("article", { name: `Question: ${question}` });
}

const NO_EVIDENCE = "No relevant documents found";
const INSUFFICIENT = "The documents don't contain enough to answer this";

/** Wait for a finished turn and say which state the backend returned. */
async function outcome(turn: ReturnType<Page["getByRole"]>) {
  const done = turn
    .getByTestId("generation")
    .or(turn.getByText(NO_EVIDENCE))
    .or(turn.getByText(INSUFFICIENT));
  await expect(done.first()).toBeVisible({ timeout: 170_000 });
  if (await turn.getByText(NO_EVIDENCE).isVisible()) return "no_evidence";
  if (await turn.getByText(INSUFFICIENT).isVisible()) return "insufficient_evidence";
  return "answered";
}

/** A sidebar link. Its accessible name also carries the shortcut hint ("Ask g a"). */
const nav = (page: Page, label: string) =>
  page
    .getByRole("navigation", { name: "Main" })
    .getByRole("link", { name: new RegExp(`^${label}`) });

const row = (page: Page, filename: string) =>
  page.getByRole("row").filter({ has: page.getByRole("link", { name: filename, exact: true }) });

test.describe("production web server", () => {
  test("the page is served securely: headers on real navigations, secure context, no dev hooks", async ({
    page,
  }) => {
    const response = await page.goto("/login");
    const headers = response!.headers();
    const csp = headers["content-security-policy"] ?? "";
    expect(csp).toContain("default-src 'self'");
    expect(csp).toContain("script-src 'self'");
    expect(csp).toContain("style-src 'self'");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).not.toMatch(/unsafe-inline|unsafe-eval|\*/);
    expect(headers["x-content-type-options"]).toBe("nosniff");
    expect(headers["cache-control"]).toBe("no-cache");
    if (SECURE) expect(headers["strict-transport-security"]).toMatch(/^max-age=\d+$/);
    else expect(headers["strict-transport-security"]).toBeUndefined();

    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
    const facts = await page.evaluate(() => ({
      secure: window.isSecureContext,
      locks: typeof navigator.locks?.request === "function",
      channel: typeof BroadcastChannel === "function",
      hooks: "__nexusDev" in window,
      inlineScripts: Array.from(document.scripts).filter((s) => !s.src).length,
      styleTags: document.querySelectorAll("style").length,
      origins: [
        ...new Set(
          performance.getEntriesByType("resource").map((entry) => new URL(entry.name).origin),
        ),
      ],
    }));
    expect(facts.secure).toBe(true);
    expect(facts.locks).toBe(true); // cross-tab coordination has its primitive
    expect(facts.channel).toBe(true);
    expect(facts.hooks).toBe(DEV_HOOKS);
    expect(facts.inlineScripts).toBe(0);
    expect(facts.origins).toEqual([BASE]); // nothing is loaded from anywhere else
  });

  test("the app's readiness check reaches the API: no false 'services unavailable' warning", async ({
    page,
  }) => {
    // Found in G2.19: the web server didn't proxy /readyz, the app got its own HTML back, and
    // every signed-in user saw the warning banner on a healthy system.
    const owner = await signupOwner();
    const asked = page.waitForResponse((r) => new URL(r.url()).pathname === "/readyz");
    await login(page, owner);
    const response = await asked;
    expect(response.status()).toBe(200);
    expect(response.headers()["content-type"]).toContain("application/json");
    expect((await response.json()).status).toBe("ready");
    await page.waitForLoadState("networkidle");
    await expect(page.getByText(/Some Orbyte services are unavailable/)).toHaveCount(0);
  });

  test("only the code a page needs is downloaded; feature chunks load on navigation", async ({
    page,
  }) => {
    const scripts: string[] = [];
    page.on("response", (response) => {
      const path = new URL(response.url()).pathname;
      if (path.startsWith("/assets/") && path.endsWith(".js")) scripts.push(path);
    });
    const feature = /\/assets\/(AskPage|MembersSection|ApiKeysSection)-/;

    await page.goto("/login");
    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
    expect(scripts.filter((s) => feature.test(s))).toEqual([]);
    const atLogin = scripts.length;

    const owner = await signupOwner();
    await login(page, owner);
    expect(scripts.filter((s) => feature.test(s))).toEqual([]);

    await nav(page, "Ask").click();
    await expect(page.getByRole("heading", { name: "Ask your documents" })).toBeVisible();
    expect(scripts.some((s) => /\/assets\/AskPage-/.test(s))).toBe(true);
    expect(scripts.some((s) => /\/assets\/(MembersSection|ApiKeysSection)-/.test(s))).toBe(false);

    await page.goto(`/w/${owner.workspace.slug}/settings/members`);
    await expect(page.getByRole("button", { name: "Invite member" })).toBeVisible();
    expect(scripts.some((s) => /\/assets\/MembersSection-/.test(s))).toBe(true);
    expect(scripts.length).toBeGreaterThan(atLogin);

    // Hashed assets come from the browser cache on the next load (immutable for a year):
    // nothing is transferred for them, not even a revalidation request.
    await page.reload();
    await expect(page.getByRole("button", { name: "Invite member" })).toBeVisible();
    const assets = await page.evaluate(() =>
      (performance.getEntriesByType("resource") as PerformanceResourceTiming[])
        .filter((entry) => new URL(entry.name).pathname.startsWith("/assets/"))
        .map((entry) => ({ path: new URL(entry.name).pathname, bytes: entry.transferSize })),
    );
    expect(assets.length).toBeGreaterThan(0);
    expect(assets.filter((asset) => asset.bytes > 0)).toEqual([]);
  });

  test("deep links, refresh, back and forward work on every authenticated route", async ({
    page,
    context,
  }) => {
    const watcher = watch(context);
    const owner = await signupOwner();
    await login(page, owner);
    const base = `/w/${owner.workspace.slug}`;
    const routes: Array<[string, string, number]> = [
      ["", "Overview", 1],
      ["/ask", "Ask your documents", 0],
      ["/knowledge", "Knowledge Base", 1],
      ["/knowledge/review", "Review", 1],
      ["/activity", "Activity", 1],
      ["/settings/profile", "Profile", 0],
      ["/settings/security", "Password & security", 0],
      ["/settings/workspace", "Workspace", 0],
      ["/settings/members", "Members", 0],
      ["/settings/api-keys", "API keys", 0],
      ["/settings/models", "Models", 0],
    ];
    for (const [path, heading, level] of routes) {
      // Direct navigation: a full page load of the nested URL, answered by the web server.
      const response = await page.goto(base + path);
      expect(response!.status(), path).toBe(200);
      const name = level ? { name: heading, level } : { name: heading };
      await expect(page.getByRole("heading", name).first(), path).toBeVisible();
      await page.reload();
      await expect(page.getByRole("heading", name).first(), `${path} after reload`).toBeVisible();
      await expect(page).toHaveURL(new RegExp(`${base}${path}$`));
    }

    await page.goto(`${base}/ask`);
    await nav(page, "Knowledge Base").click();
    await expect(page.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    await nav(page, "Activity").click();
    await expect(page.getByRole("heading", { level: 1, name: "Activity" })).toBeVisible();
    await page.goBack();
    await expect(page.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    await page.goBack();
    await expect(page.getByRole("heading", { name: "Ask your documents" })).toBeVisible();
    await page.goForward();
    await expect(page).toHaveURL(new RegExp(`${base}/knowledge$`));

    // An unknown path inside the app is the app's own Not found page, still inside the shell.
    await page.goto(`${base}/no-such-page`);
    await expect(page.getByRole("main").getByRole("heading", { name: "Not found" })).toBeVisible();
    expect(watcher.problems).toEqual([]);
  });

  test("a page whose code can't be downloaded offers a reload instead of a blank screen", async ({
    page,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.route(/\/assets\/AskPage-.*\.js$/, (route) => route.abort());
    await nav(page, "Ask").click();
    await expect(page.getByRole("heading", { name: "Reload to continue" })).toBeVisible();
    await page.unroute(/\/assets\/AskPage-.*\.js$/);
    await page.getByRole("button", { name: "Reload" }).click();
    await expect(page.getByRole("heading", { name: "Ask your documents" })).toBeVisible();
  });

  test("no Content-Security-Policy violation in either theme, on a phone, or in any dialog", async ({
    page,
    context,
  }) => {
    const watcher = watch(context);
    const violations: string[] = [];
    await page.exposeFunction("__reportCsp", (text: string) => violations.push(text));
    await page.addInitScript(() => {
      document.addEventListener("securitypolicyviolation", (event) => {
        const report = (window as unknown as { __reportCsp: (text: string) => void }).__reportCsp;
        report(
          `${event.violatedDirective} blocked ${event.blockedURI} (${event.sourceFile ?? ""})`,
        );
      });
    });
    const owner = await signupOwner();
    await login(page, owner);
    const base = `/w/${owner.workspace.slug}`;

    const tour = async (name: string) => {
      await page.goto(base);
      await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
      // Dropdown, tooltip-bearing controls, command menu, dialogs, toasts: every overlay kind.
      await page.getByRole("button", { name: /Account menu/ }).click();
      await expect(page.getByRole("menuitem", { name: "Log out" })).toBeVisible();
      await page.keyboard.press("Escape");
      await page.goto(`${base}/knowledge`);
      await page
        .getByRole("button", { name: /Upload documents/ })
        .first()
        .click();
      await expect(page.getByRole("dialog", { name: "Upload documents" })).toBeVisible();
      await page.keyboard.press("Escape");
      await page.goto(`${base}/ask`);
      await expect(page.getByLabel("Your question")).toBeVisible();
      await page.goto(`${base}/activity`);
      await expect(page.getByTestId("activity-count")).toBeVisible();
      await page.goto(`${base}/settings/members`);
      await page.getByRole("button", { name: "Invite member" }).click();
      await expect(page.getByRole("dialog", { name: "Invite a member" })).toBeVisible();
      await page.keyboard.press("Escape");
      await page.goto(`${base}/settings/api-keys`);
      await page.getByRole("button", { name: "Create API key" }).click();
      await expect(page.getByRole("dialog", { name: "Create an API key" })).toBeVisible();
      await page.keyboard.press("Escape");
      await page.goto(`${base}/settings/workspace`);
      await page.getByLabel("Name").fill(name);
      await page.getByRole("button", { name: "Save name" }).click();
      await expect(
        page.getByRole("button", { name: `Workspace: ${name}. Switch workspace` }),
      ).toBeVisible();
    };

    await tour("CSP Tour Dark"); // dark theme, desktop
    await page.keyboard.press("Control+k");
    await expect(page.getByPlaceholder("Type a command or search pages…")).toBeFocused();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitemradio", { name: "Light" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await page.keyboard.press("Escape");
    await tour("CSP Tour Light"); // light theme, desktop
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(base);
    await page.getByRole("button", { name: "Open navigation" }).click();
    await expect(page.getByRole("dialog", { name: "Navigation" })).toBeVisible();
    await page
      .getByRole("dialog", { name: "Navigation" })
      .getByRole("link", { name: /^Ask/ })
      .click();
    await expect(page.getByRole("heading", { name: "Ask your documents" })).toBeVisible();

    expect(violations).toEqual([]);
    expect(watcher.problems).toEqual([]);
  });

  test("accessibility of the production build: key pages in both themes, and a phone", async ({
    page,
  }) => {
    const owner = await signupOwner();
    await page.goto("/login");
    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
    expect(await serious(page), "login").toEqual([]);
    await login(page, owner);
    const base = `/w/${owner.workspace.slug}`;
    const pages: Array<[string, string]> = [
      ["", "Overview"],
      ["/ask", "Ask your documents"],
      ["/knowledge", "Knowledge Base"],
      ["/activity", "Activity"],
      ["/settings/security", "Password & security"],
      ["/settings/members", "Members"],
      ["/settings/api-keys", "API keys"],
    ];
    for (const theme of ["dark", "light"] as const) {
      if (theme === "light") {
        await page.getByRole("button", { name: /Account menu/ }).click();
        await page.getByRole("menuitemradio", { name: "Light" }).click();
        await page.keyboard.press("Escape");
      }
      for (const [path, heading] of pages) {
        await page.goto(base + path);
        await expect(page.getByRole("heading", { name: heading }).first()).toBeVisible();
        expect(await serious(page), `${theme} ${path || "/"}`).toEqual([]);
      }
    }
    await page.setViewportSize({ width: 390, height: 800 });
    for (const [path, heading] of pages) {
      await page.goto(base + path);
      await expect(page.getByRole("heading", { name: heading }).first()).toBeVisible();
      expect(await serious(page), `phone ${path || "/"}`).toEqual([]);
      // No horizontal scrolling on a phone.
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
        `phone width ${path || "/"}`,
      ).toBe(true);
    }
  });

  test("session cookies and storage in the deployed mode; logout in one tab ends the other", async ({
    page,
    context,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const cookies = await context.cookies();
    expect(cookies.map((c) => c.name).sort()).toEqual([COOKIES.csrf, COOKIES.refresh].sort());
    const refresh = cookies.find((c) => c.name === COOKIES.refresh)!;
    const csrf = cookies.find((c) => c.name === COOKIES.csrf)!;
    expect(refresh).toMatchObject({
      httpOnly: true,
      secure: SECURE,
      sameSite: "Strict",
      path: "/v1/auth",
    });
    expect(csrf).toMatchObject({ httpOnly: false, secure: SECURE, sameSite: "Strict", path: "/" });

    const stored = await page.evaluate(async () => ({
      local: Object.fromEntries(Object.entries(localStorage)),
      session: sessionStorage.length,
      idb: typeof indexedDB.databases === "function" ? (await indexedDB.databases()).length : 0,
      caches: (await caches.keys()).length,
      workers: (await navigator.serviceWorker.getRegistrations()).length,
      cookie: document.cookie,
    }));
    // Two UI preferences, plus (only while a renewal is in flight) a bare timestamp.
    for (const [key, value] of Object.entries(stored.local)) {
      expect(key).toMatch(/^nexus\.(theme|sidebar\.collapsed|session\.renewing)$/);
      if (key === "nexus.session.renewing") expect(value).toMatch(/^\d{1,16}$/);
    }
    expect(stored.session).toBe(0);
    expect(stored.idb).toBe(0);
    expect(stored.caches).toBe(0);
    expect(stored.workers).toBe(0);
    expect(stored.cookie).not.toContain("nexus_refresh"); // HttpOnly: invisible to scripts
    expect(JSON.stringify(stored)).not.toMatch(/eyJ[A-Za-z0-9_-]{10,}/); // no JWT anywhere

    // A second tab resumes from the cookie. Reloading both exercises refresh-token rotation
    // from two tabs; the session survives (no reuse detection).
    const other = await context.newPage();
    await other.goto(`/w/${owner.workspace.slug}/knowledge`);
    await expect(other.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    const before = refresh.value;
    await Promise.all([page.reload(), other.reload()]);
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    await expect(other.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    const rotated = (await context.cookies()).find((c) => c.name === COOKIES.refresh)!;
    expect(rotated.value).not.toBe(before); // the refresh token rotated

    // Logging out in one tab ends the other without a reload.
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitem", { name: "Log out" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(other).toHaveURL(/\/login/);
    expect((await context.cookies()).find((c) => c.name === COOKIES.refresh)).toBeUndefined();

    // The server session is really gone: the old refresh token is refused.
    const api = await apiContext();
    const replay = await api.post("/v1/auth/refresh", {
      headers: {
        Cookie: `${COOKIES.refresh}=${rotated.value}; ${COOKIES.csrf}=${csrf.value}`,
        "X-CSRF-Token": csrf.value,
        Origin: BASE,
      },
    });
    expect(replay.status()).toBe(401);
    await api.dispose();
  });

  test("an invalid session is sent to sign-in and returns to the page it wanted", async ({
    page,
    context,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await context.clearCookies();
    await page.goto(`/w/${owner.workspace.slug}/settings/security`);
    await expect(page).toHaveURL(/\/login\?next=/);
    await page.getByLabel("Email").fill(owner.email);
    await page.getByLabel("Password").fill(owner.password);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page).toHaveURL(new RegExp(`/w/${owner.workspace.slug}/settings/security$`));
    await expect(page.getByRole("heading", { name: "Password & security" })).toBeVisible();
  });

  test("workspaces stay isolated after a switch", async ({ page }) => {
    const { user, others } = await memberOfMany(1);
    const other = others[0]!.workspace;
    // A document exists only in the user's own workspace.
    const api = await apiContext();
    const created = await api.post("/v1/documents?filename=home-only.md", {
      data: Buffer.from(MANUAL),
      headers: { Authorization: `Bearer ${user.accessToken}`, "Content-Type": "text/markdown" },
    });
    expect(created.status(), await created.text()).toBe(201);
    await api.dispose();

    await login(page, user, user.workspace.slug);
    await page.goto(`/w/${user.workspace.slug}/knowledge`);
    await expect(page.getByRole("link", { name: "home-only.md", exact: true })).toBeVisible();

    await page.getByRole("button", { name: /^Workspace: .* Switch workspace$/ }).click();
    await page.getByRole("menuitem", { name: new RegExp(`^${other.name}`) }).click();
    await expect(page).toHaveURL(new RegExp(`/w/${other.slug}$`));
    await nav(page, "Knowledge Base").click();
    await expect(page.getByRole("heading", { name: "No documents yet" })).toBeVisible();
    await expect(page.getByText("home-only.md")).toHaveCount(0);
    // The old workspace's URL no longer opens its data in this session.
    await page.goto(`/w/${user.workspace.slug}/knowledge`);
    await expect(page.getByText("home-only.md")).toHaveCount(0);
  });

  test("the complete journey: sign up, upload, ask, review, activity, settings, members, keys, password", async ({
    page,
    context,
    browser,
  }) => {
    test.setTimeout(900_000);
    const watcher = watch(context);
    const slug = `g219-${Date.now().toString(36)}`;
    const email = `${slug}@example.com`;
    const states: Record<string, string> = {};

    await test.step("1-2. sign up through the form; a workspace is created", async () => {
      await page.goto("/signup");
      await page.getByLabel("Full name").fill("Journey Owner");
      await page.getByLabel("Work email").fill(email);
      await page.getByLabel("Password").fill(PASSWORD);
      await page.getByLabel("Organization name").fill("Journey Org");
      await page.getByLabel("Workspace URL").fill(slug);
      await page.getByRole("button", { name: "Create workspace" }).click();
      await expect(page).toHaveURL(new RegExp(`/w/${slug}$`));
      await expect(
        page.getByRole("button", { name: "Workspace: Journey Org. Switch workspace" }),
      ).toBeVisible();
    });

    await test.step("3-5. upload a document, wait for real ingestion, see it listed", async () => {
      await nav(page, "Knowledge Base").click();
      await page
        .getByRole("button", { name: /Upload documents/ })
        .first()
        .click();
      const dialog = page.getByRole("dialog", { name: "Upload documents" });
      await dialog.getByLabel("Choose files to upload").setInputFiles({
        name: "field-manual.md",
        mimeType: "text/markdown",
        buffer: Buffer.from(MANUAL),
      });
      await expect(dialog.getByText("Uploaded · Queued for processing")).toBeVisible();
      await dialog.getByRole("button", { name: "Done" }).click();
      await expect(row(page, "field-manual.md").getByText("Ready")).toBeVisible({
        timeout: 180_000,
      });
      await expect(row(page, "field-manual.md").getByText("Clean", { exact: true })).toBeVisible();
      await shot(page, "prod-01-knowledge");
    });

    await test.step("6-9. ask: a question the document covers, then one it doesn't", async () => {
      await nav(page, "Ask").click();
      const turn = await ask(page, RELEVANT);
      states.relevant = await outcome(turn);
      const panel = page.getByRole("complementary", { name: "Sources" });
      // Whatever the model made of it, retrieval found the document.
      expect(states.relevant).not.toBe("no_evidence");
      await expect(panel.getByText("field-manual.md").first()).toBeVisible();
      if (states.relevant === "answered") {
        const citation = turn.getByRole("button", { name: /^Source S/ }).first();
        await expect(citation).toBeVisible();
        await citation.click(); // open the cited source
        await expect(panel.getByText(/Cited in the answer/)).toBeVisible();
      }
      await shot(page, "prod-02-ask");

      const second = await ask(page, UNRELATED);
      states.unrelated = await outcome(second);
      expect(["no_evidence", "insufficient_evidence"]).toContain(states.unrelated);
    });

    await test.step("10-11. quarantine the document; it is excluded from retrieval", async () => {
      await nav(page, "Knowledge Base").click();
      await page.getByRole("button", { name: "Actions for field-manual.md" }).click();
      await page.getByRole("menuitem", { name: "Quarantine…" }).click();
      await page
        .getByRole("dialog", { name: "Quarantine field-manual.md?" })
        .getByRole("button", { name: "Quarantine" })
        .click();
      await expect(
        row(page, "field-manual.md").getByText("Quarantined", { exact: true }),
      ).toBeVisible();
      await nav(page, "Ask").click();
      const turn = await ask(page, "What time does the Larkspur depot open?");
      states.afterQuarantine = await outcome(turn);
      // The only document is quarantined, so nothing may be retrieved, whatever the model.
      expect(states.afterQuarantine).toBe("no_evidence");
      await expect(
        page.getByRole("complementary", { name: "Sources" }).getByText("field-manual.md"),
      ).toHaveCount(0);
    });

    await test.step("12. Activity shows what just happened", async () => {
      await nav(page, "Activity").click();
      await expect(page.getByTestId("activity-count")).toHaveText(/^\d+ events loaded$/);
      const count = Number((await page.getByTestId("activity-count").innerText()).split(" ")[0]);
      expect(count).toBeGreaterThanOrEqual(3); // signup, upload, trust change at least
      await page.getByLabel("Event", { exact: true }).selectOption("auth.signup");
      await expect(page.getByTestId("activity-count")).toHaveText("1 event loaded");
      await shot(page, "prod-03-activity");
    });

    await test.step("13-14. workspace settings and the Quality permission", async () => {
      await page.goto(`/w/${slug}/settings/workspace`);
      await page.getByLabel("Name").fill("Journey Org Renamed");
      await page.getByRole("button", { name: "Save name" }).click();
      await expect(
        page.getByRole("button", { name: "Workspace: Journey Org Renamed. Switch workspace" }),
      ).toBeVisible();
      const quality = page
        .getByRole("region")
        .filter({ has: page.getByRole("heading", { name: "Quality models" }) });
      await quality.getByRole("button", { name: "Enable Quality models" }).click();
      await page
        .getByRole("dialog", { name: "Enable Quality models?" })
        .getByRole("button", { name: "Enable" })
        .click();
      await expect(quality.getByRole("button", { name: "Disable Quality models" })).toBeVisible();
    });

    let memberPage: Page | undefined;
    await test.step("15. invite a member; they join; a member can't change Quality", async () => {
      await page.goto(`/w/${slug}/settings/members`);
      await page.getByRole("button", { name: "Invite member" }).click();
      const dialog = page.getByRole("dialog", { name: "Invite a member" });
      await dialog.getByLabel("Email").fill(`member-${slug}@example.com`);
      await dialog.getByLabel("Role").selectOption("member");
      await dialog.getByRole("button", { name: "Create invitation" }).click();
      const share = page.getByRole("dialog", { name: "Share this invitation link" });
      const link = await share.getByLabel("Invitation link").inputValue();
      expect(link.startsWith(`${BASE}/invite?token=`)).toBe(true); // the public origin, not localhost:5173
      await share.getByRole("button", { name: "Done, I've saved it" }).click();

      const memberContext = await browser.newContext({ ignoreHTTPSErrors: true });
      memberPage = await memberContext.newPage();
      await memberPage.goto(link);
      await expect(memberPage).toHaveURL(/\/invite$/); // the token left the address bar at once
      await memberPage.getByLabel("Full name (optional)").fill("Journey Member");
      await memberPage.getByLabel("Password").fill(PASSWORD);
      await memberPage.getByRole("button", { name: "Join workspace" }).click();
      await expect(memberPage).toHaveURL(new RegExp(`/w/${slug}$`));
      await expect(nav(memberPage, "Activity")).toHaveCount(0);
      await memberPage.goto(`/w/${slug}/settings/workspace`);
      await expect(memberPage.getByRole("heading", { name: "Quality models" })).toBeVisible();
      await expect(memberPage.getByRole("button", { name: /Quality models$/ })).toHaveCount(0);
      await memberContext.close();
    });

    await test.step("16. create an API key, use it, revoke it", async () => {
      await page.goto(`/w/${slug}/settings/api-keys`);
      await page.getByRole("button", { name: "Create API key" }).click();
      const dialog = page.getByRole("dialog", { name: "Create an API key" });
      await dialog.getByLabel("Name").fill("Journey key");
      await dialog.getByLabel("Role").selectOption("viewer");
      await dialog.getByRole("button", { name: "Create key" }).click();
      const once = page.getByRole("dialog", { name: /Copy your new key/ });
      const secret = await once.getByLabel("API key").inputValue();
      await once.getByRole("button", { name: "Done, I've saved it" }).click();

      const api = await apiContext();
      const key = { "X-API-Key": secret };
      expect((await api.get("/v1/documents", { headers: key })).status()).toBe(200);
      const stored = await page.evaluate(
        (value) =>
          JSON.stringify(Object.entries(localStorage)).includes(value) ||
          JSON.stringify(Object.entries(sessionStorage)).includes(value),
        secret,
      );
      expect(stored).toBe(false);

      await page
        .getByRole("list", { name: "active API keys" })
        .getByRole("button", { name: "Revoke key Journey key" })
        .click();
      await page
        .getByRole("dialog", { name: 'Revoke "Journey key"?' })
        .getByRole("button", { name: "Revoke key" })
        .click();
      await expect
        .poll(async () => (await api.get("/v1/documents", { headers: key })).status())
        .toBe(401);
      await api.dispose();
    });

    await test.step("17-18. change the password, sign out, sign in with the new one", async () => {
      await page.goto(`/w/${slug}/settings/security`);
      await page.getByLabel("Current password").fill(PASSWORD);
      await page.getByLabel("New password", { exact: true }).fill(NEW_PASSWORD);
      await page.getByLabel("Confirm new password").fill(NEW_PASSWORD);
      await page.getByRole("button", { name: "Change password" }).click();
      await expect(page.getByLabel("Current password")).toHaveValue("");
      await page.getByRole("button", { name: /Account menu/ }).click();
      await page.getByRole("menuitem", { name: "Log out" }).click();
      await expect(page).toHaveURL(/\/login$/);

      watcher.allow(/401/); // the next request is a deliberately wrong password
      await page.getByLabel("Email").fill(email);
      await page.getByLabel("Password").fill(PASSWORD);
      await page.getByRole("button", { name: "Sign in" }).click();
      await expect(page.getByRole("alert")).toHaveText("Email or password is incorrect.");
      await page.getByLabel("Password").fill(NEW_PASSWORD);
      await page.getByRole("button", { name: "Sign in" }).click();
      await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    });

    test.info().annotations.push({
      type: "answer-states",
      description: `${REAL_MODEL ? "real model" : "test model"}: ${JSON.stringify(states)}`,
    });
    await expect(page.getByText(/Some Orbyte services are unavailable/)).toHaveCount(0);
    console.log(
      `[journey] answer states (${REAL_MODEL ? "real" : "test"} model): ${JSON.stringify(states)}`,
    );
    expect(watcher.problems).toEqual([]);
  });

  test("an accepted invitation and a revoked member through the deployed origin", async ({
    page,
    browser,
  }) => {
    const owner = await signupOwner();
    const invitee = await signupOwner("invitee");
    await accept(await invite(owner, invitee.email, "viewer"), invitee.password);
    const context = await browser.newContext({ ignoreHTTPSErrors: true });
    const viewer = await context.newPage();
    await login(viewer, invitee, owner.workspace.slug);
    await viewer.goto(`/w/${owner.workspace.slug}/settings/members`);
    await expect(viewer.getByRole("button", { name: /Invite member|Remove/ })).toHaveCount(0);

    // The owner removes them; their open session stops working on its next request.
    await login(page, owner);
    await page.goto(`/w/${owner.workspace.slug}/settings/members`);
    const table = page.getByRole("table");
    await table.getByRole("button", { name: /^Remove E2E invitee/ }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Remove member" }).click();
    await expect(table.getByRole("button", { name: /^Remove E2E invitee/ })).toHaveCount(0);
    await viewer.reload();
    await expect(viewer).not.toHaveURL(new RegExp(`/w/${owner.workspace.slug}/settings/members$`));
    await context.close();
  });
});
