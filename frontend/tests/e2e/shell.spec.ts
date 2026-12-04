import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { accept, invite, login, signupOwner } from "./fixtures";

async function seriousViolations(page: Page, exclude: string[] = []) {
  let builder = new AxeBuilder({ page }).withTags([
    "wcag2a",
    "wcag2aa",
    "wcag21a",
    "wcag21aa",
    "wcag22aa",
  ]);
  for (const selector of exclude) builder = builder.exclude(selector);
  const result = await builder.analyze();
  return result.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.map((n) => n.target.join(" ")) }));
}

test.describe("application shell", () => {
  test("navigation follows permissions: Activity for owners/admins only", async ({
    page,
    browser,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const nav = page.getByRole("navigation", { name: "Main" });
    await expect(nav.getByRole("link", { name: /Activity/ })).toBeVisible();
    await expect(nav.getByRole("link", { name: /Assistants/ })).toHaveCount(0);

    // A member of the same workspace (separate browser profile).
    const member = await signupOwner("member");
    await accept(await invite(owner, member.email, "member"), member.password);
    const memberContext = await browser.newContext();
    const memberPage = await memberContext.newPage();
    await login(memberPage, member, owner.workspace.slug);
    const memberNav = memberPage.getByRole("navigation", { name: "Main" });
    await expect(memberNav.getByRole("link", { name: /Knowledge Base/ })).toBeVisible();
    await expect(memberNav.getByRole("link", { name: /Activity/ })).toHaveCount(0);
    await memberPage.goto(`/w/${owner.workspace.slug}/activity`);
    await expect(memberPage.getByRole("heading", { name: "No access" })).toBeVisible();
    await expect(memberPage.getByText("member", { exact: true })).toBeVisible();
    // The backend agrees (UI gating is not authorization).
    const status = await memberPage.evaluate(async () => {
      const res = await fetch("/v1/audit-log");
      return res.status;
    });
    expect(status).toBe(401); // no bearer token on a raw fetch: the API refuses
    await memberContext.close();
  });

  test("Ctrl+K opens the command menu and navigates", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.keyboard.press("Control+k");
    const input = page.getByPlaceholder("Type a command or search pages…");
    await expect(input).toBeFocused();
    await input.fill("knowledge");
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(new RegExp(`/w/${owner.workspace.slug}/knowledge$`));
    await expect(page.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
  });

  test("the command menu runs a command even when Enter follows typing with no gap", async ({
    page,
  }) => {
    // Regression (found in G2.18): the menu library applies typed text one tick late, and an
    // Enter arriving in that gap was dropped. Both events are dispatched in one task here.
    const owner = await signupOwner();
    await login(page, owner);
    await page.keyboard.press("Control+k");
    await expect(page.getByPlaceholder("Type a command or search pages…")).toBeFocused();
    await page.evaluate(() => {
      const input = document.querySelector<HTMLInputElement>("[cmdk-input]")!;
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(input, "knowledge");
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }),
      );
    });
    await expect(page).toHaveURL(new RegExp(`/w/${owner.workspace.slug}/knowledge$`));
    await expect(page.getByPlaceholder("Type a command or search pages…")).toHaveCount(0);
  });

  test("theme switching applies immediately and persists as a preference", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitemradio", { name: "Light" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    const bg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    expect(bg).toBe("rgb(246, 244, 240)"); // the paper theme's page colour (G3 tokens)
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  });

  test("keyboard: skip link, g-shortcuts, visible focus", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.reload(); // focus starts at the top of the document
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    await page.keyboard.press("Tab");
    const skip = page.getByRole("link", { name: "Skip to main content" });
    await expect(skip).toBeFocused();
    await expect(skip).toBeVisible();
    const outline = await skip.evaluate((el) => getComputedStyle(el).outlineStyle);
    expect(outline).toBe("solid");
    await page.keyboard.press("Enter");
    await page.keyboard.press("g");
    await page.keyboard.press("k");
    await expect(page).toHaveURL(/\/knowledge$/);
    await page.keyboard.press("?");
    await expect(page.getByRole("heading", { name: "Keyboard shortcuts" })).toBeVisible();
    // The dialog takes focus when its key handling is attached, a moment after it paints.
    await expect
      .poll(() => page.evaluate(() => document.activeElement?.closest('[role="dialog"]') !== null))
      .toBe(true);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("heading", { name: "Keyboard shortcuts" })).toHaveCount(0);
  });

  test("responsive: drawer on phones, icon rail on tablets", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.setViewportSize({ width: 375, height: 800 });
    await expect(page.getByRole("complementary", { name: "Sidebar" })).toHaveCount(0);
    await page.getByRole("button", { name: "Open navigation" }).click();
    const drawer = page.getByRole("dialog", { name: "Navigation" });
    await expect(drawer).toBeVisible();
    await drawer.getByRole("link", { name: /Ask/ }).click();
    await expect(page).toHaveURL(/\/ask$/);
    await expect(drawer).toHaveCount(0);

    await page.setViewportSize({ width: 900, height: 800 });
    const sidebar = page.getByRole("complementary", { name: "Sidebar" });
    await expect(sidebar).toBeVisible();
    expect((await sidebar.boundingBox())!.width).toBe(64);
    await expect(sidebar.getByRole("link", { name: "Knowledge Base" })).toBeVisible();

    await page.setViewportSize({ width: 1440, height: 900 });
    // The same width as before, read once the layout has followed the resize (reading it in
    // the same tick raced the resize in Chromium 159: Milestone 6).
    await expect.poll(async () => (await sidebar.boundingBox())!.width).toBe(240);
  });

  test("accessibility scan: no serious or critical violations", async ({ page }) => {
    const owner = await signupOwner();
    const report: Record<string, unknown> = {};
    for (const path of ["/login", "/signup", "/forgot-password", "/session-expired", "/invite"]) {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      report[path] = await seriousViolations(page);
    }
    await login(page, owner);
    report["overview (dark)"] = await seriousViolations(page);
    await page.keyboard.press("Control+k");
    await expect(page.getByPlaceholder("Type a command or search pages…")).toBeVisible();
    report["command menu"] = await seriousViolations(page);
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: /Account menu/ }).click();
    report["user menu"] = await seriousViolations(page);
    await page.getByRole("menuitemradio", { name: "Light" }).click();
    await page.waitForTimeout(400); // let the 150 ms colour transitions finish before measuring
    report["overview (light)"] = await seriousViolations(page);
    await page.goto(`/w/${owner.workspace.slug}/settings/profile`);
    await expect(page.getByRole("heading", { level: 1, name: "Profile" })).toBeVisible();
    report["settings (light)"] = await seriousViolations(page);
    await page.setViewportSize({ width: 375, height: 800 });
    await page.getByRole("button", { name: "Open navigation" }).click();
    report["mobile drawer (light)"] = await seriousViolations(page);
    console.log(JSON.stringify(report, null, 2));
    for (const [where, violations] of Object.entries(report)) expect(violations, where).toEqual([]);
  });
});
