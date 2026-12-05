/**
 * Settings and Activity against the fake backend (which follows the management API's rules):
 * every section, its permissions, one-time secrets, error handling and workspace isolation.
 */
import { screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it } from "vitest";
import { createSessionChannel } from "@/auth/channel";
import { SessionCoordinator } from "@/auth/coordinator";
import { webLocksMutex } from "@/auth/mutex";
import { TokenStore } from "@/auth/tokenStore";
import { problemResponse, TENANTS, USER_ID } from "@/test/fakeBackend";
import { createWorld, renderApp, signedIn, type World } from "@/test/renderApp";

const A = TENANTS.a.id;
const ADMIN = [
  "tenant:read",
  "tenant:update",
  "members:read",
  "members:manage",
  "roles:read",
  "documents:read",
  "documents:write",
  "chat:use",
  "gateway:use",
  "apikeys:manage",
  "audit:read",
];
const MEMBER = [
  "tenant:read",
  "members:read",
  "roles:read",
  "documents:read",
  "documents:write",
  "chat:use",
  "gateway:use",
];
const VIEWER = ["tenant:read", "members:read", "roles:read", "documents:read", "chat:use"];

async function world(role = "owner", permissions = ADMIN): Promise<World> {
  const w = createWorld();
  w.server.role = role;
  w.server.permissions = permissions;
  await signedIn(w);
  return w;
}

const stored = () =>
  JSON.stringify([
    Object.entries(window.localStorage),
    Object.entries(window.sessionStorage),
    document.cookie,
    window.location.href,
  ]);
const cached = (w: ReturnType<typeof renderApp>) =>
  JSON.stringify(
    w.runtime.queryClient
      .getQueryCache()
      .getAll()
      .map((q) => q.state.data),
  ) +
  JSON.stringify(
    w.runtime.queryClient
      .getMutationCache()
      .getAll()
      .map((m) => [m.state.data, m.state.variables]),
  );

describe("Activity", () => {
  it("lists real audit events with actors, outcome and expandable details", async () => {
    const w = await world();
    const ada = w.server.management.addMember(
      A,
      { email: "ada@example.test", full_name: "Ada Lovelace" },
      "member",
    );
    w.server.documents.record(
      { tenantId: A, userId: ada.user.id },
      "document.uploaded",
      "document",
      "d-1",
      { filename_length: 9 },
    );
    w.server.documents.record(
      { tenantId: A, userId: USER_ID },
      "member.role_changed",
      "membership",
      "m-1",
      { previous: "member", new: "admin" },
    );
    w.server.documents.record(
      { tenantId: A, userId: "ffffffff-0000-4000-8000-000000000000" },
      "auth.login.failed",
      "user",
      "u-x",
      { reset_token: "s3cret" },
      "failure",
    );
    w.server.documents.record(
      { tenantId: TENANTS.b.id, userId: USER_ID },
      "document.deleted",
      "document",
      "foreign",
    );
    const { user } = renderApp("/w/acme/activity", w);
    const list = await screen.findByRole("list", { name: "Audit events" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("A member had a failed sign-in");
    expect(rows[0]).toHaveTextContent("failure");
    expect(rows[1]).toHaveTextContent("You changed a member's role");
    expect(rows[2]).toHaveTextContent("Ada Lovelace uploaded a document");
    expect(screen.getByTestId("activity-count")).toHaveTextContent("3 events loaded");

    await user.click(within(rows[1]!).getByText("You changed a member's role"));
    expect(rows[1]).toHaveTextContent("member.role_changed");
    expect(rows[1]).toHaveTextContent("previous");
    expect(rows[1]).toHaveTextContent("admin");
    expect(rows[1]).toHaveTextContent(/req-audit-/);
    // A secret-looking detail is never shown.
    await user.click(within(rows[0]!).getByText("A member had a failed sign-in"));
    expect(rows[0]).toHaveTextContent("hidden");
    expect(rows[0]).not.toHaveTextContent("s3cret");
  });

  it("filters on the server and keeps filters in the URL", async () => {
    const w = await world();
    w.server.documents.record(
      { tenantId: A, userId: USER_ID },
      "document.deleted",
      "document",
      "d-1",
    );
    w.server.documents.record(
      { tenantId: A, userId: USER_ID },
      "document.uploaded",
      "document",
      "d-2",
      {},
      "denied",
    );
    const { user, router } = renderApp("/w/acme/activity", w);
    await screen.findByRole("list", { name: "Audit events" });
    await user.selectOptions(screen.getByLabelText("Outcome"), "denied");
    await waitFor(() =>
      expect(screen.getByTestId("activity-count")).toHaveTextContent("1 event loaded"),
    );
    expect(router.state.location.search).toBe("?outcome=denied");
    expect(
      Object.keys(w.server.received).some(
        (k) => k.startsWith("/v1/audit-log?") && k.includes("outcome=denied"),
      ),
    ).toBe(true);

    await user.selectOptions(screen.getByLabelText("Event"), "api_key.created");
    expect(
      await screen.findByRole("heading", { name: "No events match these filters" }),
    ).toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: "Clear filters" })[0]!);
    await waitFor(() =>
      expect(screen.getByTestId("activity-count")).toHaveTextContent("2 events loaded"),
    );
  });

  it("pages with the cursor", async () => {
    const w = await world();
    for (let i = 0; i < 60; i += 1)
      w.server.documents.record(
        { tenantId: A, userId: USER_ID },
        "document.uploaded",
        "document",
        `d-${i}`,
      );
    const { user } = renderApp("/w/acme/activity", w);
    await waitFor(() =>
      expect(screen.getByTestId("activity-count")).toHaveTextContent(
        "50 events loaded; more are available",
      ),
    );
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() =>
      expect(screen.getByTestId("activity-count")).toHaveTextContent("60 events loaded"),
    );
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("distinguishes empty from failed, and offers retry", async () => {
    const w = await world();
    w.server.overrides["GET /v1/audit-log?limit=50"] = () => problemResponse(500);
    const { user } = renderApp("/w/acme/activity", w);
    expect(await screen.findByText("Couldn't load activity")).toBeInTheDocument();
    expect(screen.queryByText("No activity recorded yet")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByRole("heading", { name: "No activity recorded yet" }),
    ).toBeInTheDocument();
  });

  it("is closed to roles without audit:read, even by URL, and the API is never called", async () => {
    const w = await world("member", MEMBER);
    renderApp("/w/acme/activity?outcome=denied", w);
    expect(await screen.findByRole("heading", { name: "No access" })).toBeInTheDocument();
    expect(w.server.calls).not.toContain("GET /v1/audit-log");
  });
});

describe("Profile and password", () => {
  it("shows the real profile read-only and says editing isn't available", async () => {
    const w = await world();
    renderApp("/w/acme/settings/profile", w);
    expect(await screen.findByText("user@example.test")).toBeInTheDocument();
    const section = screen.getByRole("heading", { name: "Profile", level: 2 }).closest("section")!;
    expect(within(section).getByText("Test User")).toBeInTheDocument();
    expect(within(section).getByText("owner")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByText("Editing your profile isn't available yet")).toBeInTheDocument();
  });

  it("validates before sending and keeps what was typed", async () => {
    const w = await world();
    const { user } = renderApp("/w/acme/settings/security", w);
    await user.type(await screen.findByLabelText("Current password"), "correct horse battery");
    await user.type(screen.getByLabelText("New password"), "short");
    await user.type(screen.getByLabelText("Confirm new password"), "different");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("Use at least 12 characters.")).toBeInTheDocument();
    expect(screen.getByText("The passwords don't match.")).toBeInTheDocument();
    expect(w.server.calls).not.toContain("POST /v1/me/password");
    expect(screen.getByLabelText("New password")).toHaveValue("short");
  });

  it("a wrong current password is a field error, not a sign-out", async () => {
    const w = await world();
    const { user, router, runtime } = renderApp("/w/acme/settings/security", w);
    await user.type(await screen.findByLabelText("Current password"), "not my password");
    await user.type(screen.getByLabelText("New password"), "a brand new passphrase");
    await user.type(screen.getByLabelText("Confirm new password"), "a brand new passphrase");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("The current password is incorrect.")).toBeInTheDocument();
    expect(runtime.tokens.get()).not.toBeNull();
    expect(router.state.location.pathname).toBe("/w/acme/settings/security");
    expect(w.server.stats.refreshCalls).toBe(1); // only the page-load refresh
    expect(screen.getByLabelText("New password")).toHaveValue("a brand new passphrase");
    expect(w.server.management.password).toBe("correct horse battery");
  });

  it("changes the password, clears the form and stores nothing", async () => {
    const w = await world();
    const view = renderApp("/w/acme/settings/security", w);
    const { user } = view;
    await user.type(await screen.findByLabelText("Current password"), "correct horse battery");
    await user.type(screen.getByLabelText("New password"), "a brand new passphrase");
    await user.type(screen.getByLabelText("Confirm new password"), "a brand new passphrase");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect((await screen.findAllByText("Password changed."))[0]).toBeInTheDocument();
    expect(w.server.management.password).toBe("a brand new passphrase");
    expect(screen.getByLabelText("Current password")).toHaveValue("");
    expect(screen.getByLabelText("New password")).toHaveValue("");
    expect(stored()).not.toContain("passphrase");
    expect(cached(view)).not.toContain("passphrase");
    // Honest about what doesn't exist.
    expect(screen.getByText("Password reset by email isn't available")).toBeInTheDocument();
  });

  it("shows the server's policy message and a countdown when rate limited", async () => {
    const w = await world();
    const { user } = renderApp("/w/acme/settings/security", w);
    const fill = async () => {
      await user.clear(screen.getByLabelText("Current password"));
      await user.type(screen.getByLabelText("Current password"), "correct horse battery");
      await user.clear(screen.getByLabelText("New password"));
      await user.type(screen.getByLabelText("New password"), "a brand new passphrase");
      await user.clear(screen.getByLabelText("Confirm new password"));
      await user.type(screen.getByLabelText("Confirm new password"), "a brand new passphrase");
    };
    await screen.findByLabelText("Current password");
    await fill();
    w.server.overrides["POST /v1/me/password"] = () =>
      problemResponse(422, { detail: "password must not contain NUL characters" });
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Password must not contain NUL characters",
    );
    w.server.overrides["POST /v1/me/password"] = () =>
      problemResponse(429, {}, { "retry-after": "20" });
    await user.click(screen.getByRole("button", { name: "Change password" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        /Too many attempts\. Try again in (19|20) seconds\./,
      ),
    );
    expect(screen.getByRole("button", { name: "Change password" })).toBeDisabled();
  });
});

describe("Workspace and Quality access", () => {
  it("shows the workspace and renames it without touching settings", async () => {
    const w = await world();
    w.server.management.tenant(A, "acme", "Acme").settings = { retention_days: 30 } as never;
    const { user } = renderApp("/w/acme/settings/workspace", w);
    const name = await screen.findByLabelText("Name");
    await waitFor(() => expect(name).toHaveValue("Acme"));
    expect(screen.getByText("/w/acme")).toBeInTheDocument();
    await user.clear(name);
    await user.type(name, "Acme Operations");
    await user.click(screen.getByRole("button", { name: "Save name" }));
    expect((await screen.findAllByText("Workspace name saved."))[0]).toBeInTheDocument();
    expect(w.server.received["/v1/tenant"]?.filter((b) => Object.keys(b as object).length)).toEqual(
      [{ name: "Acme Operations" }],
    );
    expect(w.server.management.tenants.get(A)).toMatchObject({
      name: "Acme Operations",
      settings: { retention_days: 30 },
    });
  });

  it("enables Quality only after confirmation and preserves every other setting", async () => {
    const w = await world();
    const tenant = w.server.management.tenant(A, "acme", "Acme");
    tenant.settings = { retention_days: 30 } as never;
    const { user } = renderApp("/w/acme/settings/workspace", w);
    const section = (await screen.findByRole("heading", { name: "Quality models" })).closest(
      "section",
    )!;
    expect(within(section).getByText("Not enabled")).toBeInTheDocument();
    // Someone else changes another setting after this page loaded.
    tenant.settings = { retention_days: 30, external_inference_enabled: true } as never;
    await user.click(within(section).getByRole("button", { name: "Enable Quality models" }));
    const confirm = await screen.findByRole("dialog", { name: "Enable Quality models?" });
    expect(tenant.settings).not.toHaveProperty("quality_models_enabled"); // nothing sent yet
    await user.click(within(confirm).getByRole("button", { name: "Enable" }));
    await waitFor(() => expect(within(section).getByText("Enabled")).toBeInTheDocument());
    // The page behind a modal is hidden from queries until the dialog has closed.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(w.server.management.tenants.get(A)?.settings).toEqual({
      retention_days: 30,
      external_inference_enabled: true,
      quality_models_enabled: true,
    });

    await user.click(within(section).getByRole("button", { name: "Disable Quality models" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Disable Quality models?" })).getByRole(
        "button",
        { name: "Disable" },
      ),
    );
    await waitFor(() => expect(within(section).getByText("Not enabled")).toBeInTheDocument());
    expect(w.server.management.tenants.get(A)?.settings).toEqual({
      retention_days: 30,
      external_inference_enabled: true,
    });
  });

  it("is read-only for members, and a refused change is reported with nothing changed", async () => {
    const w = await world("member", MEMBER);
    const first = renderApp("/w/acme/settings/workspace", w);
    await screen.findByRole("heading", { name: "Quality models" });
    expect(screen.queryByRole("button", { name: /Quality models$/ })).toBeNull();
    expect(screen.queryByLabelText("Name")).toBeNull();
    expect(screen.getAllByText(/Owners and admins can change/).length).toBeGreaterThan(0);
    first.unmount();

    // An admin whose role is reduced after the page loaded: the backend refuses.
    const w2 = await world("admin", ADMIN);
    const { user } = renderApp("/w/acme/settings/workspace", w2);
    await screen.findByRole("button", { name: "Enable Quality models" });
    w2.server.permissions = MEMBER;
    await user.click(screen.getByRole("button", { name: "Enable Quality models" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Enable Quality models?" })).getByRole(
        "button",
        { name: "Enable" },
      ),
    );
    expect((await screen.findAllByText("Couldn't change Quality access"))[0]).toBeInTheDocument();
    expect(w2.server.management.tenants.get(A)?.settings).toEqual({});
  });

  it("lists models with friendly tiers and no provider model ids", async () => {
    const w = await world();
    renderApp("/w/acme/settings/models", w);
    const table = await screen.findByRole("table");
    expect(within(table).getByText("Fast")).toBeInTheDocument();
    expect(within(table).getByText("Quality")).toBeInTheDocument();
    expect(within(table).getByText("Not enabled")).toBeInTheDocument();
    expect(table.textContent).not.toMatch(/llama3|qwen3/);
  });
});

describe("Members and invitations", () => {
  it("lists members; role changes follow the rank rules and ask first", async () => {
    const w = await world("admin", ADMIN);
    const boss = w.server.management.addMember(
      A,
      { email: "boss@example.test", full_name: "The Owner" },
      "owner",
    );
    const ada = w.server.management.addMember(
      A,
      { email: "ada@example.test", full_name: "Ada Lovelace" },
      "member",
    );
    // Members and roles are separate requests, and the table is shown as soon as the members
    // arrive: until the roles arrive too, no row has a control. Roles answer last here, the
    // order that made this test fail in CI, so the test must wait for the controls.
    w.server.slowPaths = { "/v1/roles": 60 };
    const { user } = renderApp("/w/acme/settings/members", w);
    const table = await screen.findByRole("table");
    expect(within(table).getByText("Test User")).toBeInTheDocument();
    expect(within(table).getByText("(you)")).toBeInTheDocument();
    // Wait for the control that depends on the roles first: the checks for absent controls
    // below mean nothing while no control has been rendered at all.
    const select = await within(table).findByLabelText("Role of Ada Lovelace");
    // No control for yourself or for someone above your rank.
    expect(within(table).queryByLabelText("Role of Test User")).toBeNull();
    expect(within(table).queryByLabelText("Role of The Owner")).toBeNull();
    expect(within(table).queryByRole("button", { name: "Remove The Owner" })).toBeNull();
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["member", "admin", "developer", "approver", "viewer"]);

    await user.selectOptions(select, "developer");
    const confirm = await screen.findByRole("dialog", { name: "Change role to developer?" });
    expect(
      w.server.management.members.find((m) => m.membership_id === ada.membership_id)?.role,
    ).toBe("member");
    await user.click(within(confirm).getByRole("button", { name: "Change role" }));
    expect((await screen.findAllByText("Ada Lovelace is now developer."))[0]).toBeInTheDocument();
    expect(
      w.server.management.members.find((m) => m.membership_id === ada.membership_id)?.role,
    ).toBe("developer");
    void boss;
  });

  it("removes a member after confirmation, and explains the last-owner rule", async () => {
    const w = await world();
    const ada = w.server.management.addMember(
      A,
      { email: "ada@example.test", full_name: "Ada Lovelace" },
      "member",
    );
    const { user } = renderApp("/w/acme/settings/members", w);
    await user.click(await screen.findByRole("button", { name: "Remove Ada Lovelace" }));
    const confirm = await screen.findByRole("dialog", { name: "Remove Ada Lovelace?" });
    await user.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(
      w.server.management.members.find((m) => m.membership_id === ada.membership_id)?.status,
    ).toBe("active");

    w.server.overrides[`DELETE /v1/members/${ada.membership_id}`] = () =>
      problemResponse(409, { detail: "The organization must keep at least one owner" });
    await user.click(screen.getByRole("button", { name: "Remove Ada Lovelace" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Remove Ada Lovelace?" })).getByRole(
        "button",
        { name: "Remove member" },
      ),
    );
    expect(
      (await screen.findAllByText(/a workspace must keep at least one owner/))[0],
    ).toBeInTheDocument();
    expect(screen.getByText("Ada Lovelace")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Remove Ada Lovelace" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Remove Ada Lovelace?" })).getByRole(
        "button",
        { name: "Remove member" },
      ),
    );
    await waitFor(() => expect(screen.queryByText("Ada Lovelace")).toBeNull());
    expect(
      w.server.management.members.find((m) => m.membership_id === ada.membership_id)?.status,
    ).toBe("revoked");
  });

  it("gives viewers the list only: no role controls, no invitations, no API calls for them", async () => {
    const w = await world("viewer", VIEWER);
    w.server.management.addMember(
      A,
      { email: "ada@example.test", full_name: "Ada Lovelace" },
      "member",
    );
    renderApp("/w/acme/settings/members", w);
    const table = await screen.findByRole("table");
    expect(within(table).getByText("Ada Lovelace")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: /^Role of/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Remove|Invite member/ })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Invitations" })).toBeNull();
    expect(w.server.calls).not.toContain("GET /v1/invitations");
  });

  it("creates an invitation, shows the link once, and never claims an email was sent", async () => {
    const w = await world();
    const view = renderApp("/w/acme/settings/members", w);
    const { user } = view;
    await user.click(await screen.findByRole("button", { name: "Invite member" }));
    const dialog = await screen.findByRole("dialog", { name: "Invite a member" });
    expect(dialog).toHaveTextContent("It does not send an email.");
    await user.type(within(dialog).getByLabelText("Email"), "grace@example.test");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "member");
    await user.click(within(dialog).getByRole("button", { name: "Create invitation" }));

    const share = await screen.findByRole("dialog", { name: "Share this invitation link" });
    const token = w.server.management.invitations[0]!.token;
    expect(within(share).getByLabelText("Invitation link")).toHaveValue(
      `http://localhost:3000/invite?token=${encodeURIComponent(token)}`,
    );
    expect(share).toHaveTextContent("Orbyte didn't email it.");
    expect(stored()).not.toContain(token);
    expect(cached(view)).not.toContain(token);
    await user.click(within(share).getByRole("button", { name: "Done, I've saved it" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(document.body.textContent).not.toContain(token);

    const list = await screen.findByRole("list", { name: "pending invitations" });
    expect(within(list).getByText("grace@example.test")).toBeInTheDocument();
    expect(within(list).getByText(/invited by Test User/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/email (was )?sent/i);
  });

  it("explains conflicts, keeps the form, and revokes an invitation", async () => {
    const w = await world();
    w.server.management.addMember(
      A,
      { email: "ada@example.test", full_name: "Ada Lovelace" },
      "member",
    );
    const { user } = renderApp("/w/acme/settings/members", w);
    await user.click(await screen.findByRole("button", { name: "Invite member" }));
    const dialog = await screen.findByRole("dialog", { name: "Invite a member" });
    await user.type(within(dialog).getByLabelText("Email"), "ada@example.test");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "viewer");
    await user.click(within(dialog).getByRole("button", { name: "Create invitation" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "This person is already a member.",
    );
    expect(within(dialog).getByLabelText("Email")).toHaveValue("ada@example.test");

    await user.clear(within(dialog).getByLabelText("Email"));
    await user.type(within(dialog).getByLabelText("Email"), "grace@example.test");
    await user.click(within(dialog).getByRole("button", { name: "Create invitation" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Share this invitation link" })).getByRole(
        "button",
        { name: "Done, I've saved it" },
      ),
    );
    await user.click(
      await screen.findByRole("button", { name: "Revoke invitation for grace@example.test" }),
    );
    await user.click(
      within(
        await screen.findByRole("dialog", { name: /Revoke the invitation for grace/ }),
      ).getByRole("button", { name: "Revoke invitation" }),
    );
    expect(await screen.findByText("No pending invitations.")).toBeInTheDocument();
    await user.selectOptions(screen.getAllByLabelText("Show")[1]!, "revoked");
    expect(
      await within(await screen.findByRole("list", { name: "revoked invitations" })).findByText(
        "grace@example.test",
      ),
    ).toBeInTheDocument();
  });
});

describe("API keys", () => {
  it("creates a key, shows the secret exactly once, and lists only safe metadata", async () => {
    const w = await world();
    const view = renderApp("/w/acme/settings/api-keys", w);
    const { user } = view;
    expect(await screen.findByText(/No active API keys/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Create API key" }));
    const dialog = await screen.findByRole("dialog", { name: "Create an API key" });
    // Keys can't be owner or admin.
    expect(
      within(within(dialog).getByLabelText("Role"))
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Choose a role…", "developer", "member", "viewer"]);
    await user.type(within(dialog).getByLabelText("Name"), "Docs sync");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "developer");
    await user.click(within(dialog).getByRole("button", { name: "Create key" }));

    const once = await screen.findByRole("dialog", { name: /Copy your new key/ });
    const secret = w.server.management.apiKeys[0]!.secret;
    expect(within(once).getByLabelText("API key")).toHaveValue(secret);
    expect(once).toHaveTextContent("only time the full key is shown");
    expect(stored()).not.toContain(secret);
    expect(cached(view)).not.toContain(secret);
    await user.keyboard("{Escape}"); // can't be dismissed by accident
    expect(screen.getByRole("dialog", { name: /Copy your new key/ })).toBeInTheDocument();
    await user.click(within(once).getByRole("button", { name: "Done, I've saved it" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(document.body.textContent).not.toContain(secret);
    expect(cached(view)).not.toContain(secret);

    const list = await screen.findByRole("list", { name: "active API keys" });
    expect(within(list).getByText("Docs sync")).toBeInTheDocument();
    expect(within(list).getByText(/developer · created by Test User/)).toBeInTheDocument();
    expect(within(list).getByText("active")).toBeInTheDocument();
  });

  it("revokes a key after confirmation and shows it as revoked", async () => {
    const w = await world();
    const { user } = renderApp("/w/acme/settings/api-keys", w);
    await user.click(await screen.findByRole("button", { name: "Create API key" }));
    const dialog = await screen.findByRole("dialog", { name: "Create an API key" });
    await user.type(within(dialog).getByLabelText("Name"), "Old script");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "viewer");
    await user.click(within(dialog).getByRole("button", { name: "Create key" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: /Copy your new key/ })).getByRole("button", {
        name: "Done, I've saved it",
      }),
    );
    await user.click(await screen.findByRole("button", { name: "Revoke key Old script" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: 'Revoke "Old script"?' })).getByRole(
        "button",
        { name: "Revoke key" },
      ),
    );
    expect(await screen.findByText(/No active API keys/)).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Show"), "revoked");
    const list = await screen.findByRole("list", { name: "revoked API keys" });
    expect(within(list).getByText("Old script")).toBeInTheDocument();
    expect(within(list).queryByRole("button", { name: /Revoke/ })).toBeNull();
  });

  it("keeps the form on a server failure and never fakes success", async () => {
    const w = await world();
    w.server.overrides["POST /v1/api-keys"] = () =>
      problemResponse(500, { detail: "db: connection to 10.0.0.4 refused" });
    const { user } = renderApp("/w/acme/settings/api-keys", w);
    await user.click(await screen.findByRole("button", { name: "Create API key" }));
    const dialog = await screen.findByRole("dialog", { name: "Create an API key" });
    await user.type(within(dialog).getByLabelText("Name"), "Importer");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "member");
    await user.click(within(dialog).getByRole("button", { name: "Create key" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Orbyte is having trouble right now");
    expect(alert).not.toHaveTextContent("10.0.0.4");
    expect(within(dialog).getByLabelText("Name")).toHaveValue("Importer");
    expect(screen.queryByRole("dialog", { name: /Copy your new key/ })).toBeNull();
    expect(w.server.management.apiKeys).toHaveLength(0);
  });

  it("is closed to members by URL, with no API call", async () => {
    const w = await world("member", MEMBER);
    renderApp("/w/acme/settings/api-keys", w);
    expect(await screen.findByRole("heading", { name: "No access" })).toBeInTheDocument();
    expect(w.server.calls).not.toContain("GET /v1/api-keys");
    expect(
      within(screen.getByRole("navigation", { name: "Settings" })).queryByRole("link", {
        name: "API keys",
      }),
    ).toBeNull();
  });
});

describe("Data retention (Milestone 4.1)", () => {
  const policy = (overrides: Record<string, number | null>, canEdit: boolean) => {
    const defaults = {
      deleted_document_grace_days: 7,
      conversation_days: 90,
      agent_run_days: 90,
      eval_answer_days: 30,
      audit_days: 365,
    };
    const all = {
      ...Object.fromEntries(Object.keys(defaults).map((k) => [k, null])),
      ...overrides,
    };
    return new Response(
      JSON.stringify({
        effective: Object.fromEntries(
          Object.entries(defaults).map(([k, v]) => [k, (all[k] as number | null) ?? v]),
        ),
        overrides: all,
        defaults,
        bounds: {
          deleted_document_grace_days: { min: 1, max: 30 },
          conversation_days: { min: 7, max: 730 },
          agent_run_days: { min: 7, max: 730 },
          eval_answer_days: { min: 1, max: 365 },
          audit_days: { min: 365, max: 2555 },
        },
        can_edit: canEdit,
        platform: {
          backup_retention_days: 30,
          deleted_conversation_grace_days: 7,
          api_key_default_expiry_days: 90,
          legal_holds_override_retention: true,
        },
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  };

  it("shows the policy to everyone and lets owners change it within the limits", async () => {
    const w = await world();
    w.server.overrides["GET /v1/retention"] = () => policy({}, true);
    const { user } = renderApp("/w/acme/settings/data-retention", w);
    expect(await screen.findByText(/Permanently purged 7 days after deletion/)).toBeInTheDocument();
    expect(screen.getByText(/A legal hold placed by your operator/)).toBeInTheDocument();
    expect(screen.getByText(/Backups are kept for 30 days/)).toBeInTheDocument();
    expect(screen.getByText(/A conversation you delete is permanently removed/)).toHaveTextContent(
      "7 days later",
    );
    const audit = screen.getByLabelText("Audit log (days)");
    await user.type(audit, "30");
    await user.click(screen.getByRole("button", { name: "Save retention settings" }));
    expect(await screen.findByText(/Audit log: enter 365–2555 days/)).toBeInTheDocument();
    expect(w.server.calls).not.toContain("PUT /v1/retention");
    await user.clear(audit);
    await user.type(screen.getByLabelText("Conversations (days)"), "30");
    w.server.overrides["PUT /v1/retention"] = () => policy({ conversation_days: 30 }, true);
    w.server.overrides["GET /v1/retention"] = () => policy({ conversation_days: 30 }, true);
    await user.click(screen.getByRole("button", { name: "Save retention settings" }));
    expect(await screen.findByText(/Deleted 30 days after their last message/)).toBeInTheDocument();
    expect(w.server.calls).toContain("PUT /v1/retention");
    // (the list also holds the GET refetches' empty bodies)
    expect(w.server.received["/v1/retention"]).toContainEqual({
      deleted_document_grace_days: null,
      conversation_days: 30,
      agent_run_days: null,
      eval_answer_days: null,
      audit_days: null,
    });
  });

  it("is read-only for anyone who isn't an owner", async () => {
    const w = await world("viewer", VIEWER);
    w.server.overrides["GET /v1/retention"] = () => policy({ audit_days: 400 }, false);
    renderApp("/w/acme/settings/data-retention", w);
    expect(await screen.findByText(/Kept for 400 days/)).toBeInTheDocument();
    expect(screen.getByText("Only workspace owners can change these periods.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save retention settings" })).toBeNull();
  });

  it("creates API keys that expire in 90 days unless another lifetime is chosen", async () => {
    const w = await world();
    const { user } = renderApp("/w/acme/settings/api-keys", w);
    await user.click(await screen.findByRole("button", { name: "Create API key" }));
    const dialog = await screen.findByRole("dialog", { name: "Create an API key" });
    expect(within(dialog).queryByRole("option", { name: "Never" })).toBeNull();
    await user.type(within(dialog).getByLabelText("Name"), "Nightly sync");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "viewer");
    await user.click(within(dialog).getByRole("button", { name: "Create key" }));
    await screen.findByRole("dialog", { name: /Copy your new key/ });
    const sent = w.server.received["/v1/api-keys"]?.at(-1) as { expires_at: string };
    const days = (new Date(sent.expires_at).getTime() - Date.now()) / 86_400_000;
    expect(days).toBeGreaterThan(89.9);
    expect(days).toBeLessThan(90.1);
  });
});

describe("errors, isolation and accessibility", () => {
  it("shows a load failure with retry instead of an empty list", async () => {
    const w = await world();
    w.server.overrides["GET /v1/members?status=active&limit=50"] = () => problemResponse(500);
    const { user } = renderApp("/w/acme/settings/members", w);
    expect(await screen.findByText("Couldn't load members")).toBeInTheDocument();
    expect(screen.queryByText("No active members.")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("table")).toBeInTheDocument();
  });

  it("recovers from a brief network failure by itself, and reports one on a change", async () => {
    const w = await world();
    // Reads retry network errors: one dropped request doesn't surface as an error.
    w.server.overrides["GET /v1/api-keys?status=active&limit=50"] = () => {
      throw new TypeError("Failed to fetch");
    };
    const { user } = renderApp("/w/acme/settings/api-keys", w);
    expect(
      await screen.findByText(/No active API keys/, undefined, { timeout: 6000 }),
    ).toBeInTheDocument();
    // Changes never retry: the failure is shown and the form is kept.
    w.server.overrides["POST /v1/api-keys"] = () => {
      throw new TypeError("Failed to fetch");
    };
    await user.click(screen.getByRole("button", { name: "Create API key" }));
    const dialog = await screen.findByRole("dialog", { name: "Create an API key" });
    await user.type(within(dialog).getByLabelText("Name"), "Importer");
    await user.selectOptions(within(dialog).getByLabelText("Role"), "member");
    await user.click(within(dialog).getByRole("button", { name: "Create key" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Can't reach Orbyte. Check your connection.",
    );
    expect(within(dialog).getByLabelText("Name")).toHaveValue("Importer");
    expect(w.server.calls.filter((c) => c === "POST /v1/api-keys")).toHaveLength(1);
  }, 15_000);

  it("drops settings data when the workspace changes in another tab", async () => {
    const w = await world();
    w.server.management.addMember(
      A,
      { email: "acme-only@example.test", full_name: "Acme Only" },
      "member",
    );
    const { router, runtime } = renderApp("/w/acme/settings/members", w);
    expect(await screen.findByText("Acme Only")).toBeInTheDocument();
    const other = new SessionCoordinator({
      fetch: w.server.fetch,
      tokens: new TokenStore(),
      mutex: webLocksMutex(w.hub.view("other")),
      channel: createSessionChannel(w.bus.open(), "other"),
      readCsrf: () => w.server.jar.csrf ?? null,
    });
    await other.bootstrap();
    await other.switchTenant(TENANTS.b.id);
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/beta"));
    const queries = runtime.queryClient.getQueryCache().getAll();
    expect(JSON.stringify(queries.map((q) => q.state.data))).not.toContain(
      "acme-only@example.test",
    );
    expect(JSON.stringify(queries.map((q) => q.queryKey))).not.toContain(A);
    await router.navigate("/w/beta/settings/members");
    await screen.findByRole("table");
    expect(screen.queryByText("Acme Only")).toBeNull();
    other.dispose();
  });

  it("has no serious or critical accessibility violations in the settings sections and Activity", async () => {
    const w = await world();
    w.server.management.addMember(
      A,
      { email: "ada@example.test", full_name: "Ada Lovelace" },
      "member",
    );
    w.server.documents.record(
      { tenantId: A, userId: USER_ID },
      "document.uploaded",
      "document",
      "d-1",
    );
    for (const path of ["security", "workspace", "members", "api-keys", "models"]) {
      const view = renderApp(`/w/acme/settings/${path}`, w);
      await screen.findByRole("navigation", { name: "Settings" });
      await waitFor(() =>
        expect(
          screen.queryAllByRole("status").every((s) => s.getAttribute("aria-busy") !== "true"),
        ).toBe(true),
      );
      const result = await axe.run(view.container, {
        rules: { "color-contrast": { enabled: false } },
      });
      expect(
        result.violations
          .filter((v) => v.impact === "serious" || v.impact === "critical")
          .map((v) => `${path}: ${v.id}`),
      ).toEqual([]);
      view.unmount();
    }
    const view = renderApp("/w/acme/activity", w);
    await screen.findByRole("list", { name: "Audit events" });
    const result = await axe.run(view.container, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(
      result.violations.filter((v) => v.impact === "serious" || v.impact === "critical"),
    ).toEqual([]);
  }, 20_000);
});
