import { expect, test } from "@playwright/test";
import { auditCount, csrfFrom, login, signupOwner } from "./fixtures";
import { COOKIES, SECURE } from "./target";

test.describe("authentication against the real API", () => {
  test("sign-in keeps tokens out of every browser store; the refresh cookie is HttpOnly", async ({
    page,
    context,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);

    const storage = await page.evaluate(async () => ({
      local: Object.fromEntries(Object.keys(localStorage).map((k) => [k, localStorage.getItem(k)])),
      session: sessionStorage.length,
      idb:
        typeof indexedDB.databases === "function"
          ? (await indexedDB.databases()).map((d) => d.name)
          : [],
      cookie: document.cookie,
      url: location.href,
    }));
    expect(storage.session).toBe(0);
    expect(storage.idb).toEqual([]);
    // Two UI preferences, plus (only while a renewal is in flight) a bare timestamp.
    for (const [key, value] of Object.entries(storage.local)) {
      expect(key).toMatch(/^nexus\.(theme|sidebar\.collapsed|session\.renewing)$/);
      if (key === "nexus.session.renewing") expect(value).toMatch(/^\d{1,16}$/);
    }
    // JavaScript sees only the CSRF cookie (by design); never the refresh token.
    expect(storage.cookie).not.toContain("nexus_refresh"); // either cookie name
    expect(storage.cookie).not.toMatch(/eyJ[A-Za-z0-9_-]{10,}/); // no JWT anywhere readable
    expect(storage.url).not.toMatch(/token|eyJ/);
    expect(JSON.stringify(storage.local)).not.toMatch(/eyJ/);

    const cookies = await context.cookies();
    const refresh = cookies.find((c) => c.name === COOKIES.refresh);
    expect(refresh).toBeDefined();
    // Behind TLS both cookies are Secure and carry the __Secure-/__Host- prefixes.
    expect(refresh).toMatchObject({
      httpOnly: true,
      sameSite: "Strict",
      path: "/v1/auth",
      secure: SECURE,
    });
    const csrf = cookies.find((c) => c.name === COOKIES.csrf);
    expect(csrf).toMatchObject({ httpOnly: false, sameSite: "Strict", path: "/", secure: SECURE });
    // Exactly these two cookies exist: nothing else is ever set.
    expect(cookies.map((c) => c.name).sort()).toEqual([COOKIES.csrf, COOKIES.refresh].sort());
  });

  test("wrong password shows the generic message", async ({ page }) => {
    const owner = await signupOwner();
    await page.goto("/login");
    await page.getByLabel("Email").fill(owner.email);
    await page.getByLabel("Password").fill("not the password at all");
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("alert")).toHaveText("Email or password is incorrect.");
  });

  test("a page reload resumes the session from the HttpOnly cookie", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.goto(`/w/${owner.workspace.slug}/knowledge`);
    await expect(page.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
  });

  test("leaving a page while it is still starting never costs the session", async ({ page }) => {
    // Found in G2.19. Every page load renews the session. When the page was left while that
    // request was in flight, the server had rotated the refresh token but the browser never got
    // the new cookie; the next page presented the old token and the server revoked the session
    // as token reuse. Two quick reloads could sign a user out.
    const owner = await signupOwner();
    await login(page, owner);
    const base = `/w/${owner.workspace.slug}`;
    for (let i = 0; i < 25; i += 1) {
      // Start loading one page and leave it almost at once, at a slightly different moment
      // each time, so some departures land inside the renewal request.
      await page.goto(`${base}/settings/security`, { waitUntil: "commit" });
      await page.waitForTimeout(i * 8);
      await page.goto(`${base}/settings/members`, { waitUntil: "load" });
    }
    await expect(page).toHaveURL(new RegExp(`${base}/settings/members$`));
    await expect(page.getByRole("heading", { name: "Members" }).first()).toBeVisible();
    expect(await auditCount(owner, owner.workspace.slug, "auth.refresh.reuse_detected")).toBe(0);
  });

  test("logout ends the server session; a reload stays signed out", async ({ page, context }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitem", { name: "Log out" }).click();
    await expect(page).toHaveURL(/\/login$/);
    expect((await context.cookies()).find((c) => c.name === COOKIES.refresh)).toBeUndefined();
    await page.goto(`/w/${owner.workspace.slug}`);
    await expect(page).toHaveURL(/\/login\?next=/);
  });

  test("a revoked session sends the user to 'session ended', keeping next", async ({
    page,
    context,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.goto(`/w/${owner.workspace.slug}/ask`);
    await expect(page.getByRole("heading", { level: 1, name: "Ask" })).toBeVisible();
    // End the session on the server out of band (same browser cookies, not through the app).
    const res = await context.request.post("/v1/auth/logout", {
      headers: { "X-CSRF-Token": csrfFrom(await context.cookies()) },
    });
    expect(res.status()).toBe(204);
    expect(await page.evaluate(() => window.__nexusDev!.refresh())).toBe("session-ended");
    await expect(page).toHaveURL(
      new RegExp(`/session-expired\\?next=%2Fw%2F${owner.workspace.slug}%2Fask$`),
    );
    await expect(page.getByRole("heading", { name: "Your session ended" })).toBeVisible();
  });

  test("signup creates a workspace and lands in it", async ({ page }) => {
    const slug = `e2e-signup-${Date.now().toString(36)}`;
    await page.goto("/signup");
    await page.getByLabel("Full name").fill("Signup Tester");
    await page.getByLabel("Work email").fill(`${slug}@example.com`);
    await page.getByLabel("Password").fill("correct horse battery staple");
    await page.getByLabel("Organization name").fill("Signup Test Org");
    await page.getByLabel("Workspace URL").fill(slug);
    await page.getByRole("button", { name: "Create workspace" }).click();
    await expect(page).toHaveURL(new RegExp(`/w/${slug}$`));
    await expect(
      page.getByRole("button", { name: "Workspace: Signup Test Org. Switch workspace" }),
    ).toBeVisible();
  });
});
