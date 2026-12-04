/**
 * App-level integration: real routes, guards, session provider, shell and auth pages against the
 * fake backend (refresh rotation and reuse detection included).
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it } from "vitest";
import { createSessionChannel } from "@/auth/channel";
import { SessionCoordinator } from "@/auth/coordinator";
import { webLocksMutex } from "@/auth/mutex";
import { TokenStore } from "@/auth/tokenStore";
import { problemResponse, TENANTS } from "@/test/fakeBackend";
import { createWorld, renderApp, signedIn } from "@/test/renderApp";

async function axeViolations(container: Element) {
  const result = await axe.run(container, {
    // jsdom has no layout or computed colours; contrast is covered by contrast.test.ts and the
    // Playwright axe scan in a real browser.
    rules: { "color-contrast": { enabled: false } },
  });
  return result.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
}

describe("authentication", () => {
  it("redirects an anonymous visitor to sign-in, keeping a safe next, then signs in", async () => {
    const { router, user } = renderApp("/w/acme/knowledge");
    await screen.findByRole("heading", { name: "Sign in to your workspace" });
    expect(router.state.location.pathname).toBe("/login");
    expect(router.state.location.search).toBe("?next=%2Fw%2Facme%2Fknowledge");

    await user.type(screen.getByLabelText("Email"), "user@example.test");
    await user.type(screen.getByLabelText("Password"), "wrong password!");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Email or password is incorrect.");

    await user.type(screen.getByLabelText("Password"), "correct horse battery");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByRole("heading", { level: 1, name: "Knowledge Base" });
    expect(router.state.location.pathname).toBe("/w/acme/knowledge");
  });

  it("keeps nothing auth-related in browser storage after signing in", async () => {
    const { user, runtime } = renderApp("/login");
    await user.type(await screen.findByLabelText("Email"), "user@example.test");
    await user.type(screen.getByLabelText("Password"), "correct horse battery");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    const token = runtime.tokens.get()!;
    const stored = [
      ...Object.keys(window.localStorage).map((k) => `${k}=${window.localStorage.getItem(k)}`),
      ...Object.keys(window.sessionStorage).map((k) => `${k}=${window.sessionStorage.getItem(k)}`),
      document.cookie,
      window.location.href,
    ].join("\n");
    expect(stored).not.toContain(token.accessToken);
    expect(stored).not.toContain(token.csrfToken);
    expect(window.sessionStorage.length).toBe(0);
    // Two UI preferences, plus (only while a renewal is in flight) a bare timestamp.
    for (const [key, value] of Object.entries(window.localStorage)) {
      expect(key).toMatch(/^nexus\.(theme|sidebar\.collapsed|session\.renewing)$/);
      if (key === "nexus.session.renewing") expect(value).toMatch(/^\d{1,16}$/);
    }
  });

  it("shows a countdown on 429 and keeps the button disabled", async () => {
    const world = createWorld();
    world.server.overrides["POST /v1/auth/login"] = () =>
      problemResponse(429, {}, { "retry-after": "30" });
    const { user } = renderApp("/login", world);
    await user.type(await screen.findByLabelText("Email"), "user@example.test");
    await user.type(screen.getByLabelText("Password"), "whatever");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /Too many attempts\. Try again in (29|30) seconds\./,
    );
    expect(screen.getByRole("button", { name: "Sign in" })).toBeDisabled();
  });

  it("explains 503 and network failures without server internals", async () => {
    const world = createWorld();
    world.server.overrides["POST /v1/auth/login"] = () =>
      problemResponse(503, { detail: "redis down at 10.0.0.5" });
    const { user } = renderApp("/login", world);
    await user.type(await screen.findByLabelText("Email"), "user@example.test");
    await user.type(screen.getByLabelText("Password"), "whatever");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Sign-in is temporarily unavailable.");
    expect(alert).not.toHaveTextContent("redis");

    world.server.overrides["POST /v1/auth/login"] = () => {
      throw new TypeError("Failed to fetch");
    };
    await user.type(screen.getByLabelText("Password"), "whatever");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Can't reach Orbyte. Check your connection.",
      ),
    );
  });

  it("validates fields on the client before calling the API", async () => {
    const world = createWorld();
    const { user } = renderApp("/login", world);
    await user.click(await screen.findByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("Enter your email address.")).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toHaveAttribute("aria-invalid", "true");
    expect(world.server.received["/v1/auth/login"]).toBeUndefined();
  });

  it("switches signup to 'Registration is closed' on 404", async () => {
    const world = createWorld();
    world.server.overrides["POST /v1/auth/signup"] = () => problemResponse(404);
    const { user } = renderApp("/signup", world);
    await user.type(await screen.findByLabelText("Full name"), "Ada");
    await user.type(screen.getByLabelText("Work email"), "ada@example.test");
    await user.type(screen.getByLabelText("Password"), "a long enough passphrase");
    await user.type(screen.getByLabelText("Organization name"), "Ada Labs");
    expect(screen.getByLabelText("Workspace URL")).toHaveValue("ada-labs");
    await user.click(screen.getByRole("button", { name: "Create workspace" }));
    expect(
      await screen.findByRole("heading", { name: "Registration is closed" }),
    ).toBeInTheDocument();
  });

  it("shows signup conflicts and policy messages", async () => {
    const world = createWorld();
    world.server.overrides["POST /v1/auth/signup"] = () => problemResponse(409);
    const { user } = renderApp("/signup", world);
    await user.type(await screen.findByLabelText("Work email"), "ada@example.test");
    await user.type(screen.getByLabelText("Password"), "a long enough passphrase");
    await user.type(screen.getByLabelText("Organization name"), "Ada Labs");
    await user.click(screen.getByRole("button", { name: "Create workspace" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "That workspace URL or email is already in use.",
    );
    world.server.overrides["POST /v1/auth/signup"] = () =>
      problemResponse(422, { detail: "This organization slug is reserved" });
    await user.click(screen.getByRole("button", { name: "Create workspace" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("This organization slug is reserved"),
    );
  });

  it("takes the invitation token out of the URL immediately and never shows it", async () => {
    window.history.replaceState(null, "", "/invite?token=invite-token-ok");
    const world = createWorld();
    const { user, router, container } = renderApp("/invite", world);
    await screen.findByRole("heading", { name: "Accept your invitation" });
    expect(window.location.search).toBe("");
    expect(container.textContent).not.toContain("invite-token-ok");
    await user.type(screen.getByLabelText("Password"), "a long enough passphrase");
    await user.click(screen.getByRole("button", { name: "Join workspace" }));
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(router.state.location.pathname).toBe("/w/beta");
    expect(world.server.received["/v1/invitations/accept"]).toEqual([
      { token: "invite-token-ok", password: "a long enough passphrase" },
    ]);
  });

  it("reports an invalid invitation", async () => {
    window.history.replaceState(null, "", "/invite?token=expired");
    const { user } = renderApp("/invite");
    await user.type(await screen.findByLabelText("Password"), "whatever");
    await user.click(screen.getByRole("button", { name: "Join workspace" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This invitation is invalid or has expired.",
    );
  });

  it("the forgot-password page sends nothing and points to the administrator", async () => {
    renderApp("/forgot-password");
    expect(
      await screen.findByText(/Password resets are done by your Orbyte administrator/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
  });
});

describe("session lifecycle", () => {
  it("resumes the session on page load and signs out to /login, clearing the cache", async () => {
    const world = createWorld();
    await signedIn(world);
    const { user, router, runtime } = renderApp("/w/acme", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(runtime.queryClient.getQueryCache().getAll().length).toBeGreaterThan(0);
    await user.click(screen.getByRole("button", { name: /Account menu/ }));
    await user.click(await screen.findByRole("menuitem", { name: "Log out" }));
    await screen.findByRole("heading", { name: "Sign in to your workspace" });
    expect(router.state.location.pathname).toBe("/login");
    expect(runtime.tokens.get()).toBeNull();
    expect(
      runtime.queryClient
        .getQueryCache()
        .getAll()
        .filter((q) => q.queryKey[0] === "t"),
    ).toHaveLength(0);
    expect(world.server.liveSessions()).toHaveLength(0);
  });

  it("sends the user to /session-expired (with next) when the session is revoked", async () => {
    const world = createWorld();
    await signedIn(world);
    const { router, runtime } = renderApp("/w/acme/ask", world);
    await screen.findByRole("heading", { level: 1, name: "Ask" });
    world.server.revokeAll();
    await runtime.coordinator.refresh().catch(() => undefined);
    await screen.findByRole("heading", { name: "Your session ended" });
    expect(router.state.location.pathname).toBe("/session-expired");
    expect(router.state.location.search).toBe("?next=%2Fw%2Facme%2Fask");
  });

  it("follows a workspace switch made in another tab and drops the old workspace's cache", async () => {
    const world = createWorld();
    await signedIn(world);
    const { router, runtime } = renderApp("/w/acme/knowledge", world);
    await screen.findByRole("heading", { level: 1, name: "Knowledge Base" });
    expect(
      runtime.queryClient
        .getQueryCache()
        .getAll()
        .some((q) => q.queryKey.includes(TENANTS.a.id)),
    ).toBe(true);

    // Another tab of the same browser profile.
    const tokens = new TokenStore();
    const other = new SessionCoordinator({
      fetch: world.server.fetch,
      tokens,
      mutex: webLocksMutex(world.hub.view("other")),
      channel: createSessionChannel(world.bus.open(), "other"),
      readCsrf: () => world.server.jar.csrf ?? null,
    });
    await other.bootstrap();
    await other.switchTenant(TENANTS.b.id);

    await waitFor(() => expect(router.state.location.pathname).toBe("/w/beta"));
    await screen.findByText("Switched to Beta in another tab.");
    const keys = runtime.queryClient
      .getQueryCache()
      .getAll()
      .map((q) => JSON.stringify(q.queryKey));
    expect(keys.some((k) => k.includes(TENANTS.a.id))).toBe(false);
    expect(world.server.stats.reuseDetected).toBe(0);
    other.dispose();
  });
});

describe("workspace URLs", () => {
  it("offers an explicit switch for another workspace the user belongs to", async () => {
    const world = createWorld();
    await signedIn(world);
    const { user, router } = renderApp("/w/beta/knowledge", world);
    await screen.findByRole("heading", { name: "Switch to Beta?" });
    expect(world.server.currentSession()?.tenantId).toBe(TENANTS.a.id); // never switched silently
    await user.click(screen.getByRole("button", { name: "Switch to Beta" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/beta"));
    expect(world.server.currentSession()?.tenantId).toBe(TENANTS.b.id);
  });

  it("answers 404 for a workspace the user does not belong to", async () => {
    const world = createWorld();
    await signedIn(world);
    renderApp("/w/not-mine", world);
    expect(await screen.findByRole("heading", { name: "Not found" })).toBeInTheDocument();
  });
});

describe("application shell", () => {
  it("shows Activity to roles with audit:read and hides it otherwise; the page answers 403", async () => {
    const world = createWorld();
    await signedIn(world);
    const owner = renderApp("/w/acme", world);
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: /Activity/ })).toBeInTheDocument();
    owner.unmount();

    world.server.role = "member";
    world.server.permissions = [
      "tenant:read",
      "members:read",
      "documents:read",
      "documents:write",
      "chat:use",
      "gateway:use",
    ];
    renderApp("/w/acme/activity", world);
    expect(await screen.findByRole("heading", { name: "No access" })).toBeInTheDocument();
    expect(screen.getByText("member")).toBeInTheDocument();
    const memberNav = screen.getByRole("navigation", { name: "Main" });
    expect(within(memberNav).queryByRole("link", { name: /Activity/ })).toBeNull();
    expect(within(memberNav).getByRole("link", { name: /Knowledge Base/ })).toBeInTheDocument();
  });

  it("hides settings sections the role cannot open", async () => {
    const world = createWorld();
    world.server.role = "viewer";
    world.server.permissions = [
      "tenant:read",
      "members:read",
      "roles:read",
      "documents:read",
      "chat:use",
    ];
    await signedIn(world);
    renderApp("/w/acme/settings/profile", world);
    const nav = await screen.findByRole("navigation", { name: "Settings" });
    const labels = within(nav)
      .getAllByRole("link")
      .map((a) => a.textContent);
    // Milestone 4.1: everyone who can read the workspace sees its retention policy (read-only).
    expect(labels).toEqual([
      "Profile",
      "Password & security",
      "Workspace",
      "Data retention",
      "Members",
    ]);
  });

  it("opens the command menu with Ctrl+K and navigates", async () => {
    const world = createWorld();
    await signedIn(world);
    const { user, router } = renderApp("/w/acme", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    await user.keyboard("{Control>}k{/Control}");
    const input = await screen.findByPlaceholderText("Type a command or search pages…");
    await user.type(input, "knowledge");
    await user.keyboard("{Enter}");
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/acme/knowledge"));
  });

  it("runs the typed command even when Enter follows the last keystroke with no gap", async () => {
    // Regression test: Enter used to be dropped when it arrived before the menu had applied the
    // new search text (seen intermittently in the browser suite on a busy machine).
    const world = createWorld();
    await signedIn(world);
    const { user, router } = renderApp("/w/acme", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    await user.keyboard("{Control>}k{/Control}");
    const input = await screen.findByPlaceholderText("Type a command or search pages…");
    // Synchronous events, no awaiting between them.
    fireEvent.change(input, { target: { value: "knowledge" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/acme/knowledge"));
  });

  it("navigates with g-shortcuts but not while typing", async () => {
    const world = createWorld();
    await signedIn(world);
    const { user, router } = renderApp("/w/acme", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    await user.keyboard("ga");
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/acme/ask"));
    await user.keyboard("?");
    expect(await screen.findByRole("heading", { name: "Keyboard shortcuts" })).toBeInTheDocument();
  });

  it("switches theme from the user menu and stores only the preference", async () => {
    const world = createWorld();
    await signedIn(world);
    const { user } = renderApp("/w/acme", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    await user.click(screen.getByRole("button", { name: /Account menu/ }));
    await user.click(await screen.findByRole("menuitemradio", { name: "Light" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(window.localStorage.getItem("nexus.theme")).toBe("light");
    window.localStorage.clear();
    document.documentElement.setAttribute("data-theme", "dark");
  });

  it("has no serious or critical axe violations on sign-in and the shell", async () => {
    const login = renderApp("/login");
    await screen.findByRole("heading", { name: "Sign in to your workspace" });
    expect(await axeViolations(login.container)).toEqual([]);
    login.unmount();

    const world = createWorld();
    await signedIn(world);
    const shell = renderApp("/w/acme", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(await axeViolations(shell.container)).toEqual([]);
  });
});
