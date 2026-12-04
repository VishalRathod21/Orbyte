/**
 * Cross-tab refresh coordination in a real browser (Web Locks + BroadcastChannel) against the real
 * backend's rotation and reuse detection. The API runs with a 60 s access-token lifetime.
 */
import { expect, test, type Page } from "@playwright/test";
import { auditCount, csrfFrom, login, signupOwner, trackRefreshes } from "./fixtures";

const dev = (page: Page) => ({
  refresh: () => page.evaluate(() => window.__nexusDev!.refresh()),
  count: () => page.evaluate(() => window.__nexusDev!.refreshCount()),
  burst: (n: number) => page.evaluate((k) => window.__nexusDev!.burst(k), n),
  breakToken: () => page.evaluate(() => window.__nexusDev!.breakAccessToken()),
  crossTab: () => page.evaluate(() => window.__nexusDev!.crossTab()),
});

test.describe("two tabs, one session", () => {
  test("Web Locks are used (cross-tab mode)", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    expect(await dev(page).crossTab()).toBe(true);
  });

  test("simultaneous refreshes in two tabs never overlap and never trigger reuse detection", async ({
    page,
    context,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const second = await context.newPage();
    await second.goto(`/w/${owner.workspace.slug}`);
    await expect(second.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

    const tracker = trackRefreshes(context);
    const outcomes = await Promise.all(
      Array.from({ length: 5 }, () => [dev(page).refresh(), dev(second).refresh()]).flat(),
    );
    expect(outcomes).toEqual(Array(10).fill("ok"));
    expect(tracker.maxInflight).toBe(1);
    expect(tracker.statuses.every((s) => s === 200)).toBe(true);
    expect(await dev(page).burst(1)).toEqual(["ok"]);
    expect(await dev(second).burst(1)).toEqual(["ok"]);
    expect(await auditCount(owner, owner.workspace.slug, "auth.refresh.reuse_detected")).toBe(0);
  });

  test("simultaneous 401s in a tab cause exactly one refresh", async ({ page, context }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const tracker = trackRefreshes(context);
    expect(await dev(page).breakToken()).toBe(true);
    expect(await dev(page).burst(6)).toEqual(Array(6).fill("ok"));
    expect(tracker.started).toBe(1);
  });

  test("two tabs stay signed in through multiple natural refresh cycles", async ({
    page,
    context,
  }) => {
    test.setTimeout(240_000);
    const owner = await signupOwner();
    await login(page, owner);
    const second = await context.newPage();
    await second.goto(`/w/${owner.workspace.slug}`);
    await expect(second.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    const tracker = trackRefreshes(context);
    const start = [await dev(page).count(), await dev(second).count()];

    // 60 s tokens refresh 15 s before expiry: a cycle every ~45 s per tab.
    await page.waitForTimeout(140_000);

    const end = [await dev(page).count(), await dev(second).count()];
    expect(end[0]! - start[0]!).toBeGreaterThanOrEqual(2);
    expect(end[1]! - start[1]!).toBeGreaterThanOrEqual(2);
    expect(tracker.maxInflight).toBe(1);
    expect(tracker.statuses.every((s) => s === 200)).toBe(true);
    expect(await dev(page).burst(1)).toEqual(["ok"]);
    expect(await dev(second).burst(1)).toEqual(["ok"]);
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    await expect(second.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    expect(await auditCount(owner, owner.workspace.slug, "auth.refresh.reuse_detected")).toBe(0);
  });

  test("a tab closed while holding the lock does not leave a permanent lock", async ({
    page,
    context,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const holder = await context.newPage();
    await holder.goto(`/w/${owner.workspace.slug}`);
    await expect(holder.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    // The holder tab grabs the session lock and never releases it.
    await holder.evaluate(() => {
      void navigator.locks.request("nexus-session", () => new Promise(() => {}));
    });
    const pending = dev(page).refresh();
    const raced = await Promise.race([
      pending,
      page.waitForTimeout(1_500).then(() => "still-waiting"),
    ]);
    expect(raced).toBe("still-waiting");
    await holder.close(); // the browser releases the closed tab's locks
    expect(await pending).toBe("ok");
    expect(await dev(page).burst(1)).toEqual(["ok"]);
  });

  test("a refresh failure ends the session in every tab", async ({ page, context }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const second = await context.newPage();
    await second.goto(`/w/${owner.workspace.slug}/knowledge`);
    await expect(second.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    const res = await context.request.post("/v1/auth/logout", {
      headers: { "X-CSRF-Token": csrfFrom(await context.cookies()) },
    });
    expect(res.status()).toBe(204);
    expect(await dev(page).refresh()).toBe("session-ended");
    await expect(page).toHaveURL(/\/session-expired/);
    await expect(second).toHaveURL(/\/session-expired\?next=/);
  });

  test("logout in one tab signs out the other", async ({ page, context }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const second = await context.newPage();
    await second.goto(`/w/${owner.workspace.slug}`);
    await expect(second.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitem", { name: "Log out" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(second).toHaveURL(/\/login$/);
    await expect(second.getByText("You signed out in another tab.").first()).toBeVisible();
  });
});
