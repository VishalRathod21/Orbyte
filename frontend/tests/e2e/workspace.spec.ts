import { expect, test, type Page } from "@playwright/test";
import { auditCount, login, memberOfMany } from "./fixtures";

const keysOf = (page: Page) => page.evaluate(() => JSON.stringify(window.__nexusDev!.queryKeys()));

async function switchVia(page: Page, name: string) {
  await page.getByRole("button", { name: /^Workspace: .* Switch workspace$/ }).click();
  await page.getByRole("menuitem", { name: new RegExp(`^${name}`) }).click();
}

test.describe("workspace switching", () => {
  test("switching in one tab moves the other tab and clears the old workspace's data", async ({
    page,
    context,
  }) => {
    const { user, others } = await memberOfMany(1);
    const home = user.workspace;
    const target = others[0]!.workspace;
    await login(page, user, home.slug);
    const second = await context.newPage();
    await second.goto(`/w/${home.slug}/knowledge`);
    await expect(second.getByRole("heading", { level: 1, name: "Knowledge Base" })).toBeVisible();
    await expect.poll(() => keysOf(second)).toContain(home.id);

    await switchVia(page, target.name);
    await expect(page).toHaveURL(new RegExp(`/w/${target.slug}$`));
    await expect(second).toHaveURL(new RegExp(`/w/${target.slug}$`));
    await expect(
      second.getByText(`Switched to ${target.name} in another tab.`).first(),
    ).toBeVisible();
    await expect(
      second.getByRole("button", { name: `Workspace: ${target.name}. Switch workspace` }),
    ).toBeVisible();
    for (const tab of [page, second]) {
      const keys = await keysOf(tab);
      expect(keys).not.toContain(home.id);
    }
    expect(await auditCount(user, target.slug, "auth.refresh.reuse_detected")).toBe(0);
  });

  test("simultaneous switches from two tabs end with both tabs in the same workspace", async ({
    page,
    context,
  }) => {
    const { user, others } = await memberOfMany(2);
    const [b, c] = [others[0]!.workspace, others[1]!.workspace];
    await login(page, user, user.workspace.slug);
    const second = await context.newPage();
    await second.goto(`/w/${user.workspace.slug}`);
    await expect(second.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

    // Open both menus, then choose different workspaces at the same moment.
    await page.getByRole("button", { name: /^Workspace: .* Switch workspace$/ }).click();
    await second.getByRole("button", { name: /^Workspace: .* Switch workspace$/ }).click();
    await Promise.all([
      page.getByRole("menuitem", { name: new RegExp(`^${b.name}`) }).click(),
      second.getByRole("menuitem", { name: new RegExp(`^${c.name}`) }).click(),
    ]);
    // Converged = both tabs on the same workspace (URL and session) for two consecutive samples,
    // one second apart. A tab may pass through the other tab's choice first: the lock serializes
    // the two switches, and the later one wins.
    const sample = async () => {
      const urls = [new URL(page.url()).pathname, new URL(second.url()).pathname];
      const tenants = await Promise.all(
        [page, second].map((t) => t.evaluate(() => window.__nexusDev!.tenantId())),
      );
      return JSON.stringify({ urls, tenants });
    };
    let previous = "";
    await expect
      .poll(
        async () => {
          const now = await sample();
          const { urls, tenants } = JSON.parse(now) as { urls: string[]; tenants: string[] };
          const agreed =
            urls[0] === urls[1] &&
            tenants[0] === tenants[1] &&
            [`/w/${b.slug}`, `/w/${c.slug}`].includes(urls[0]!) &&
            tenants[0] === (urls[0] === `/w/${b.slug}` ? b.id : c.id);
          const stable = agreed && now === previous;
          previous = now;
          return stable;
        },
        { timeout: 20_000, intervals: [1_000] },
      )
      .toBe(true);
    const finalSlug = new URL(page.url()).pathname.split("/")[2]!;
    const finalId = finalSlug === b.slug ? b.id : c.id;
    for (const tab of [page, second]) {
      expect(await tab.evaluate(() => window.__nexusDev!.tenantId())).toBe(finalId);
      expect(await tab.evaluate(() => window.__nexusDev!.burst(1))).toEqual(["ok"]);
    }
    expect(await auditCount(user, finalSlug, "auth.refresh.reuse_detected")).toBe(0);
  });

  test("workspace URLs are validated against memberships", async ({ page }) => {
    const { user, others } = await memberOfMany(1);
    const other = others[0]!.workspace;
    await login(page, user, user.workspace.slug);

    await page.goto("/w/definitely-not-a-member/knowledge");
    await expect(page.getByRole("heading", { name: "Not found" })).toBeVisible();

    await page.goto(`/w/${other.slug}/knowledge`);
    await expect(page.getByRole("heading", { name: `Switch to ${other.name}?` })).toBeVisible();
    // Nothing switched silently: the session is still in the home workspace.
    expect(await page.evaluate(() => window.__nexusDev!.tenantId())).toBe(user.workspace.id);
    await page.getByRole("button", { name: `Switch to ${other.name}` }).click();
    await expect(page).toHaveURL(new RegExp(`/w/${other.slug}$`));
  });
});
