/**
 * The public read-only demo's flag (deploy/cloud-demo): what the app offers when the demo's
 * edge has marked the page, and that an ordinary installation is untouched.
 */
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TENANTS } from "@/test/fakeBackend";
import { createWorld, renderApp, signedIn } from "@/test/renderApp";
import { isPublicDemo, PUBLIC_DEMO_ENTRY } from "./publicDemo";

function markAsDemo(content = "1") {
  const meta = document.createElement("meta");
  meta.name = "orbyte-public-demo";
  meta.content = content;
  document.head.append(meta);
}

class NeverIntersecting {
  observe() {}
  unobserve() {}
  disconnect() {}
}

afterEach(() => {
  document.head.querySelectorAll('meta[name="orbyte-public-demo"]').forEach((m) => m.remove());
  vi.unstubAllGlobals();
});

describe("public demo flag", () => {
  it("is off unless the page carries exactly the edge's marker", () => {
    expect(isPublicDemo()).toBe(false);
    markAsDemo("0");
    expect(isPublicDemo()).toBe(false);
    markAsDemo("1");
    expect(isPublicDemo()).toBe(false); // the first marker wins; "0" is not the marker
    document.head.querySelector('meta[name="orbyte-public-demo"]')!.remove();
    expect(isPublicDemo()).toBe(true);
  });

  it("leads visitors to the demo's entry page instead of sign-up and sign-in", async () => {
    vi.stubGlobal("IntersectionObserver", NeverIntersecting);
    markAsDemo();
    const { world } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    const entry = screen.getAllByRole("link", { name: "Try the read-only demo" });
    expect(entry.length).toBeGreaterThanOrEqual(3); // header, hero, final section, footer
    // A plain link, so the browser loads the edge's page (the app has no such route).
    for (const link of entry) expect(link).toHaveAttribute("href", PUBLIC_DEMO_ENTRY);
    expect(screen.queryByRole("link", { name: "Get started" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Sign in" })).toBeNull();
    expect(world.server.calls).toEqual([]);
  });

  it("replaces the sign-in form with an explanation and the entry link", async () => {
    markAsDemo();
    const { world } = renderApp("/login");
    await screen.findByRole("heading", { name: "This is the public demo" });
    expect(screen.queryByLabelText("Email")).toBeNull();
    expect(screen.queryByLabelText("Password")).toBeNull();
    expect(screen.getByRole("link", { name: "Try the read-only demo" })).toHaveAttribute(
      "href",
      PUBLIC_DEMO_ENTRY,
    );
    expect(world.server.calls.some((c) => c.includes("/v1/auth/login"))).toBe(false);
  });

  it("tells a signed-in visitor what the demo is, until dismissed", async () => {
    markAsDemo();
    const world = createWorld();
    await signedIn(world);
    renderApp(`/w/${TENANTS.a.slug}`, world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    const banner = screen.getByText(/Public read-only demo: public sample documents only/);
    expect(banner).toHaveTextContent("Uploads, agents and approvals are switched off");
    expect(banner).toHaveTextContent("Don't enter personal or confidential information");
    await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(/Public read-only demo/)).toBeNull();
  });

  it("changes nothing in an ordinary installation", async () => {
    const world = createWorld();
    await signedIn(world);
    renderApp(`/w/${TENANTS.a.slug}`, world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(screen.queryByText(/Public read-only demo/)).toBeNull();
    expect(screen.queryByRole("link", { name: "Try the read-only demo" })).toBeNull();
  });
});
