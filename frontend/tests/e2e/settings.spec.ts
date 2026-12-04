/**
 * G2.18: Settings and Activity in a real browser against the real API. Nothing here is mocked:
 * every assertion about permissions is also checked with a direct API call.
 */
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import {
  accept,
  invite,
  login,
  memberOfMany,
  PASSWORD,
  signupOwner,
  type Account,
} from "./fixtures";
import { apiContext, BASE, escapeRegExp } from "./target";

const SHOTS = process.env.NEXUS_E2E_SCREENSHOTS;
const NEW_PASSWORD = "a brand new passphrase 2026";

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png` });
}

async function serious(page: Page) {
  const result = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  return result.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => ({ id: v.id, nodes: v.nodes.map((n) => n.target.join(" ")) }));
}

async function api(account: { email: string; password: string }, slug: string) {
  const ctx = await apiContext();
  const res = await ctx.post("/v1/auth/login", {
    data: { email: account.email, password: account.password, tenant_slug: slug },
  });
  expect(res.status(), await res.text()).toBe(200);
  const token = (await res.json()).access_token as string;
  return { ctx, headers: { Authorization: `Bearer ${token}` } };
}

const settings = (owner: Account, section: string) =>
  `/w/${owner.workspace.slug}/settings/${section}`;

test.describe("Activity", () => {
  test("shows real audit events, filters on the server, and is closed to members", async ({
    page,
    browser,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.goto(`/w/${owner.workspace.slug}/activity`);
    const list = page.getByRole("list", { name: "Audit events" });
    await expect(list.getByText("You created the workspace")).toBeVisible();
    await expect(list.getByText("You signed in").first()).toBeVisible();
    await list.getByText("You created the workspace").click();
    const row = list.getByRole("listitem").filter({ hasText: "You created the workspace" });
    await expect(row.getByText("auth.signup")).toBeVisible();
    await expect(row.getByText("Reference")).toBeVisible();
    await shot(page, "settings-01-activity");

    await page.getByLabel("Event", { exact: true }).selectOption("auth.signup");
    await expect(page).toHaveURL(/action=auth\.signup/);
    await expect(page.getByTestId("activity-count")).toHaveText("1 event loaded");
    await page.getByLabel("Outcome").selectOption("denied");
    await expect(
      page.getByRole("heading", { name: "No events match these filters" }),
    ).toBeVisible();

    // A member: hidden in navigation, refused by URL, refused by the API.
    const member = await signupOwner("member");
    await accept(await invite(owner, member.email, "member"), member.password);
    const context = await browser.newContext();
    const memberPage = await context.newPage();
    await login(memberPage, member, owner.workspace.slug);
    await expect(
      memberPage.getByRole("navigation", { name: "Main" }).getByRole("link", { name: /Activity/ }),
    ).toHaveCount(0);
    await memberPage.goto(`/w/${owner.workspace.slug}/activity`);
    await expect(memberPage.getByRole("heading", { name: "No access" })).toBeVisible();
    await context.close();
    const asMember = await api(member, owner.workspace.slug);
    expect((await asMember.ctx.get("/v1/audit-log", { headers: asMember.headers })).status()).toBe(
      403,
    );
    await asMember.ctx.dispose();
  });
});

test.describe("Profile and password", () => {
  test("profile is read-only; a wrong password is an error, not a sign-out; a change takes effect", async ({
    page,
    browser,
  }) => {
    const owner = await signupOwner();
    // Another signed-in browser for the same account.
    const otherContext = await browser.newContext();
    const otherPage = await otherContext.newPage();
    await login(otherPage, owner);

    await login(page, owner);
    await page.goto(settings(owner, "profile"));
    await expect(page.getByText(owner.email).first()).toBeVisible();
    await expect(page.getByRole("textbox")).toHaveCount(0);
    await expect(page.getByText("Editing your profile isn't available yet")).toBeVisible();

    await page.goto(settings(owner, "security"));
    await page.getByLabel("Current password").fill("definitely not my password");
    await page.getByLabel("New password", { exact: true }).fill(NEW_PASSWORD);
    await page.getByLabel("Confirm new password").fill(NEW_PASSWORD);
    await page.getByRole("button", { name: "Change password" }).click();
    await expect(page.getByText("The current password is incorrect.")).toBeVisible();
    await expect(page).toHaveURL(/\/settings\/security$/); // still signed in
    await expect(page.getByLabel("New password", { exact: true })).toHaveValue(NEW_PASSWORD);
    await shot(page, "settings-02-password-error");

    await page.getByLabel("Current password").fill(PASSWORD);
    await page.getByRole("button", { name: "Change password" }).click();
    await expect(page.getByText("Password changed.").first()).toBeVisible();
    await expect(page.getByLabel("Current password")).toHaveValue("");
    const stored = await page.evaluate(() =>
      JSON.stringify([
        Object.entries(localStorage),
        Object.entries(sessionStorage),
        document.cookie,
      ]),
    );
    expect(stored).not.toContain("passphrase");

    // This session still works; the other browser's session was revoked by the server.
    expect(await page.evaluate(() => window.__nexusDev!.burst(1))).toEqual(["ok"]);
    expect(await otherPage.evaluate(() => window.__nexusDev!.refresh())).toBe("session-ended");
    await expect(otherPage).toHaveURL(/\/session-expired/);
    await otherContext.close();

    // The old password no longer signs in; the new one does.
    const ctx = await apiContext();
    expect(
      (
        await ctx.post("/v1/auth/login", { data: { email: owner.email, password: PASSWORD } })
      ).status(),
    ).toBe(401);
    expect(
      (
        await ctx.post("/v1/auth/login", { data: { email: owner.email, password: NEW_PASSWORD } })
      ).status(),
    ).toBe(200);
    await ctx.dispose();
  });
});

test.describe("Workspace and Quality access", () => {
  test("rename; enable and disable Quality while preserving other settings; refused for members and API keys", async ({
    page,
  }) => {
    const owner = await signupOwner();
    const { ctx, headers } = await api(owner, owner.workspace.slug);
    // An unrelated setting already stored for this workspace.
    expect(
      (
        await ctx.patch("/v1/tenant", {
          data: { settings: { retention_note: "keep-90-days" } },
          headers,
        })
      ).status(),
    ).toBe(200);

    await login(page, owner);
    await page.goto(settings(owner, "workspace"));
    await expect(page.getByLabel("Name")).toHaveValue(owner.workspace.name);
    await page.getByLabel("Name").fill("Renamed Workspace");
    await page.getByRole("button", { name: "Save name" }).click();
    await expect(page.getByText("Workspace name saved.").first()).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Workspace: Renamed Workspace. Switch workspace" }),
    ).toBeVisible();

    const quality = page
      .locator("section")
      .filter({ has: page.getByRole("heading", { name: "Quality models" }) });
    await expect(quality.getByText("Not enabled")).toBeVisible();
    await quality.getByRole("button", { name: "Enable Quality models" }).click();
    const confirm = page.getByRole("dialog", { name: "Enable Quality models?" });
    await shot(page, "settings-03-quality-confirm");
    await confirm.getByRole("button", { name: "Enable" }).click();
    await expect(quality.getByText("Enabled", { exact: true })).toBeVisible();
    let stored = (await (await ctx.get("/v1/tenant", { headers })).json()).settings;
    expect(stored).toEqual({ retention_note: "keep-90-days", quality_models_enabled: true });
    await shot(page, "settings-04-workspace");

    // The model list now offers Quality.
    await page.goto(settings(owner, "models"));
    const qualityRow = page.getByRole("row").filter({ hasText: "echo-quality" });
    await expect(qualityRow.getByText("Available")).toBeVisible();
    await shot(page, "settings-05-models");

    await page.goto(settings(owner, "workspace"));
    await quality.getByRole("button", { name: "Disable Quality models" }).click();
    await page
      .getByRole("dialog", { name: "Disable Quality models?" })
      .getByRole("button", { name: "Disable" })
      .click();
    await expect(quality.getByText("Not enabled")).toBeVisible();
    stored = (await (await ctx.get("/v1/tenant", { headers })).json()).settings;
    expect(stored).toEqual({ retention_note: "keep-90-days" });

    // The change is audited.
    const audit = await (await ctx.get("/v1/audit-log?action=tenant.updated", { headers })).json();
    expect(audit.items.length).toBeGreaterThanOrEqual(3);

    // A member and an API key are refused by the backend.
    const member = await signupOwner("member");
    await accept(await invite({ ...owner }, member.email, "member"), member.password);
    const asMember = await api(member, owner.workspace.slug);
    expect(
      (
        await asMember.ctx.patch("/v1/tenant", {
          data: { settings: { quality_models_enabled: true } },
          headers: asMember.headers,
        })
      ).status(),
    ).toBe(403);
    await asMember.ctx.dispose();
    const key = await ctx.post("/v1/api-keys", {
      data: { name: "e2e", role: "developer" },
      headers,
    });
    const secret = (await key.json()).secret as string;
    expect(
      (
        await ctx.patch("/v1/tenant", {
          data: { settings: { quality_models_enabled: true } },
          headers: { "X-API-Key": secret },
        })
      ).status(),
    ).toBe(403);
    expect((await (await ctx.get("/v1/tenant", { headers })).json()).settings).toEqual({
      retention_note: "keep-90-days",
    });
    await ctx.dispose();
  });

  test("members see workspace settings read-only", async ({ page }) => {
    const owner = await signupOwner();
    const member = await signupOwner("member");
    await accept(await invite(owner, member.email, "member"), member.password);
    await login(page, member, owner.workspace.slug);
    await page.goto(settings(owner, "workspace"));
    await expect(page.getByRole("heading", { name: "Quality models" })).toBeVisible();
    await expect(page.getByRole("button", { name: /Quality models$/ })).toHaveCount(0);
    await expect(page.getByLabel("Name")).toHaveCount(0);
  });
});

test.describe("Members and invitations", () => {
  test("invite by link, accept, change role, remove; the removed member loses access", async ({
    page,
    browser,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.goto(settings(owner, "members"));
    const table = page.getByRole("table");
    await expect(table.getByText("(you)")).toBeVisible();
    await expect(table.getByRole("combobox")).toHaveCount(0); // nobody changes their own role

    const email = `invitee-${Date.now().toString(36)}@example.com`;
    await page.getByRole("button", { name: "Invite member" }).click();
    const dialog = page.getByRole("dialog", { name: "Invite a member" });
    await expect(dialog).toContainText("It does not send an email.");
    await dialog.getByLabel("Email").fill(email);
    await dialog.getByLabel("Role").selectOption("member");
    await dialog.getByRole("button", { name: "Create invitation" }).click();
    const share = page.getByRole("dialog", { name: "Share this invitation link" });
    const link = await share.getByLabel("Invitation link").inputValue();
    expect(link).toMatch(new RegExp(`^${escapeRegExp(BASE)}/invite\\?token=.+`));
    await shot(page, "settings-06-invitation-link");
    const token = new URL(link).searchParams.get("token")!;
    const stored = await page.evaluate(() =>
      JSON.stringify([
        Object.entries(localStorage),
        Object.entries(sessionStorage),
        document.cookie,
        location.href,
      ]),
    );
    expect(stored).not.toContain(token);
    await share.getByRole("button", { name: "Done, I've saved it" }).click();
    await expect(page.getByText(token)).toHaveCount(0);
    await expect(
      page.getByRole("list", { name: "pending invitations" }).getByText(email),
    ).toBeVisible();

    // The invited person opens the link in their own browser and joins.
    const inviteeContext = await browser.newContext();
    const inviteePage = await inviteeContext.newPage();
    await inviteePage.goto(link);
    await inviteePage.getByLabel("Full name (optional)").fill("Grace Hopper");
    await inviteePage.getByLabel("Password").fill(PASSWORD);
    await inviteePage.getByRole("button", { name: "Join workspace" }).click();
    await expect(inviteePage).toHaveURL(new RegExp(`/w/${owner.workspace.slug}$`));

    await page.reload();
    await expect(table.getByText("Grace Hopper")).toBeVisible();
    await page.getByLabel("Show").nth(1).selectOption("accepted");
    await expect(
      page.getByRole("list", { name: "accepted invitations" }).getByText(email),
    ).toBeVisible();

    await table.getByLabel("Role of Grace Hopper").selectOption("developer");
    await page
      .getByRole("dialog", { name: "Change role to developer?" })
      .getByRole("button", { name: "Change role" })
      .click();
    await expect(page.getByText("Grace Hopper is now developer.").first()).toBeVisible();
    await expect(table.getByLabel("Role of Grace Hopper")).toHaveValue("developer");
    await shot(page, "settings-07-members");

    await table.getByRole("button", { name: "Remove Grace Hopper" }).click();
    await page
      .getByRole("dialog", { name: "Remove Grace Hopper?" })
      .getByRole("button", { name: "Remove member" })
      .click();
    await expect(table.getByText("Grace Hopper")).toHaveCount(0);
    // The removed member's session no longer works.
    expect(await inviteePage.evaluate(() => window.__nexusDev!.burst(1))).not.toEqual(["ok"]);
    await inviteeContext.close();
  });

  test("an admin cannot manage the owner, in the UI or through the API", async ({ page }) => {
    const owner = await signupOwner();
    const admin = await signupOwner("admin");
    await accept(await invite(owner, admin.email, "admin"), admin.password);
    await login(page, admin, owner.workspace.slug);
    await page.goto(settings(owner, "members"));
    const table = page.getByRole("table");
    const ownerRow = table.getByRole("row").filter({ hasText: owner.email });
    await expect(ownerRow.getByRole("combobox")).toHaveCount(0);
    await expect(ownerRow.getByRole("button", { name: /Remove/ })).toHaveCount(0);

    const asAdmin = await api(admin, owner.workspace.slug);
    const members = (
      await (await asAdmin.ctx.get("/v1/members", { headers: asAdmin.headers })).json()
    ).items as Array<{ membership_id: string; role: string }>;
    const target = members.find((m) => m.role === "owner")!;
    expect(
      (
        await asAdmin.ctx.patch(`/v1/members/${target.membership_id}`, {
          data: { role: "member" },
          headers: asAdmin.headers,
        })
      ).status(),
    ).toBe(403);
    expect(
      (
        await asAdmin.ctx.delete(`/v1/members/${target.membership_id}`, {
          headers: asAdmin.headers,
        })
      ).status(),
    ).toBe(403);
    await asAdmin.ctx.dispose();
  });
});

test.describe("API keys", () => {
  test("create shows the secret once; the key works, can't administer, and stops after revocation", async ({
    page,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.goto(settings(owner, "api-keys"));
    await expect(page.getByText(/No active API keys/)).toBeVisible();
    await page.getByRole("button", { name: "Create API key" }).click();
    const dialog = page.getByRole("dialog", { name: "Create an API key" });
    await dialog.getByLabel("Name").fill("Docs sync");
    await dialog.getByLabel("Role").selectOption("developer");
    await dialog.getByLabel("Expires").selectOption("30");
    await dialog.getByRole("button", { name: "Create key" }).click();
    const once = page.getByRole("dialog", { name: /Copy your new key/ });
    const secret = await once.getByLabel("API key").inputValue();
    expect(secret.length).toBeGreaterThan(20);
    await shot(page, "settings-08-api-key-once");
    const stored = await page.evaluate(async () =>
      JSON.stringify([
        Object.entries(localStorage),
        Object.entries(sessionStorage),
        typeof indexedDB.databases === "function" ? await indexedDB.databases() : [],
        document.cookie,
        location.href,
      ]),
    );
    expect(stored).not.toContain(secret);
    await page.keyboard.press("Escape");
    await expect(once).toBeVisible(); // not dismissable by accident
    await once.getByRole("button", { name: "Done, I've saved it" }).click();
    await expect(page.getByText(secret)).toHaveCount(0);
    const list = page.getByRole("list", { name: "active API keys" });
    await expect(list.getByText("Docs sync")).toBeVisible();
    await expect(list.getByText(/developer · created by/)).toBeVisible();
    await shot(page, "settings-09-api-keys");
    await page.reload();
    await expect(list.getByText("Docs sync")).toBeVisible();
    await expect(page.getByText(secret)).toHaveCount(0); // gone for good

    // The real key: reads work, administration is refused.
    const ctx = await apiContext();
    const key = { "X-API-Key": secret };
    expect((await ctx.get("/v1/documents", { headers: key })).status()).toBe(200);
    expect((await ctx.get("/v1/api-keys", { headers: key })).status()).toBe(403);
    expect(
      (
        await ctx.post("/v1/invitations", {
          data: { email: "x@example.com", role: "viewer" },
          headers: key,
        })
      ).status(),
    ).toBe(403);
    expect((await ctx.get("/v1/audit-log", { headers: key })).status()).toBe(403);

    await list.getByRole("button", { name: "Revoke key Docs sync" }).click();
    await page
      .getByRole("dialog", { name: 'Revoke "Docs sync"?' })
      .getByRole("button", { name: "Revoke key" })
      .click();
    await expect(page.getByText(/No active API keys/)).toBeVisible();
    expect((await ctx.get("/v1/documents", { headers: key })).status()).toBe(401);
    await ctx.dispose();
    await page.getByLabel("Show").selectOption("revoked");
    await expect(
      page.getByRole("list", { name: "revoked API keys" }).getByText("Docs sync"),
    ).toBeVisible();
  });
});

test.describe("Permissions, isolation and accessibility", () => {
  test("a viewer can't open restricted pages by URL or change anything", async ({ page }) => {
    const owner = await signupOwner();
    const viewer = await signupOwner("viewer");
    await accept(await invite(owner, viewer.email, "viewer"), viewer.password);
    await login(page, viewer, owner.workspace.slug);
    for (const path of ["activity", "settings/api-keys", "settings/models"]) {
      await page.goto(`/w/${owner.workspace.slug}/${path}`);
      await expect(page.getByRole("heading", { name: "No access" })).toBeVisible();
    }
    await page.goto(settings(owner, "members"));
    await expect(page.getByRole("table").getByText(owner.email)).toBeVisible();
    await expect(page.getByRole("button", { name: /Invite member|Remove/ })).toHaveCount(0);
    await expect(page.getByRole("combobox", { name: /^Role of/ })).toHaveCount(0);
    const nav = page.getByRole("navigation", { name: "Settings" });
    await expect(nav.getByRole("link")).toHaveText([
      "Profile",
      "Password & security",
      "Workspace",
      "Data retention", // Milestone 4.1: the policy is shown to every member, read-only
      "Members",
    ]);
    await page.goto(settings(owner, "data-retention"));
    await expect(page.getByRole("heading", { name: "Data retention" }).first()).toBeVisible();
    await expect(page.getByRole("button", { name: /Change|Edit|Save/ })).toHaveCount(0);

    const asViewer = await api(viewer, owner.workspace.slug);
    expect(
      (
        await asViewer.ctx.post("/v1/invitations", {
          data: { email: "x@example.com", role: "viewer" },
          headers: asViewer.headers,
        })
      ).status(),
    ).toBe(403);
    expect(
      (
        await asViewer.ctx.post("/v1/api-keys", {
          data: { name: "x", role: "viewer" },
          headers: asViewer.headers,
        })
      ).status(),
    ).toBe(403);
    await asViewer.ctx.dispose();
  });

  test("switching workspace shows the other workspace's settings and none of the old data", async ({
    page,
  }) => {
    const { user, others } = await memberOfMany(1);
    const target = others[0]!;
    await login(page, user, user.workspace.slug);
    await page.goto(settings(user, "members"));
    await expect(page.getByRole("table").getByText(user.email)).toBeVisible();
    await page.getByRole("button", { name: /^Workspace: .* Switch workspace$/ }).click();
    await page.getByRole("menuitem", { name: new RegExp(`^${target.workspace.name}`) }).click();
    await expect(page).toHaveURL(new RegExp(`/w/${target.workspace.slug}$`));
    await page.goto(`/w/${target.workspace.slug}/settings/members`);
    const table = page.getByRole("table");
    await expect(table.getByText(target.email)).toBeVisible();
    const keys = await page.evaluate(() => JSON.stringify(window.__nexusDev!.queryKeys()));
    expect(keys).not.toContain(user.workspace.id);
    await page.goto(`/w/${target.workspace.slug}/settings/workspace`);
    await expect(page.getByText(`/w/${target.workspace.slug}`)).toBeVisible();
  });

  test("accessibility scan of Activity and Settings in both themes", async ({ page }) => {
    const owner = await signupOwner();
    await login(page, owner);
    const report: Record<string, unknown> = {};
    const pages: Array<[string, string, string]> = [
      ["activity", "activity", "Audit events"],
      ["profile", "settings/profile", ""],
      ["security", "settings/security", ""],
      ["workspace", "settings/workspace", ""],
      ["members", "settings/members", ""],
      ["api keys", "settings/api-keys", ""],
      ["models", "settings/models", ""],
    ];
    const scan = async (theme: string) => {
      for (const [name, path] of pages) {
        await page.goto(`/w/${owner.workspace.slug}/${path}`);
        await page.waitForLoadState("networkidle");
        report[`${name} (${theme})`] = await serious(page);
      }
      await page.goto(settings(owner, "members"));
      await page.getByRole("button", { name: "Invite member" }).click();
      await expect(page.getByRole("dialog", { name: "Invite a member" })).toBeVisible();
      report[`invite dialog (${theme})`] = await serious(page);
      await page.keyboard.press("Escape");
      await page.goto(settings(owner, "api-keys"));
      await page.getByRole("button", { name: "Create API key" }).click();
      await expect(page.getByRole("dialog", { name: "Create an API key" })).toBeVisible();
      report[`create key dialog (${theme})`] = await serious(page);
      await page.keyboard.press("Escape");
    };
    await scan("dark");
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitemradio", { name: "Light" }).click();
    await page.waitForTimeout(400);
    await scan("light");
    await page.goto(settings(owner, "security"));
    await shot(page, "settings-10-security-light");
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(settings(owner, "members"));
    await page.waitForLoadState("networkidle");
    report["members (phone)"] = await serious(page);
    await shot(page, "settings-11-members-phone");
    console.log(JSON.stringify(report, null, 2));
    for (const [where, violations] of Object.entries(report)) expect(violations, where).toEqual([]);
  });
});
