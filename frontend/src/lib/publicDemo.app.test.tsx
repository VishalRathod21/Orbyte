/**
 * The public read-only demo's flag (deploy/cloud-demo): what the app offers when the demo's
 * edge has marked the page, and that an ordinary installation is untouched.
 */
import { screen, within } from "@testing-library/react";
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
    // Retrieval-only, said plainly; nothing about a model provider writing answers.
    expect(banner).toHaveTextContent(
      "It is retrieval-only: a question returns the relevant passages with their citations, and no answer is generated, because no inference model is configured.",
    );
    expect(banner).not.toHaveTextContent(/external|provider|answers may/i);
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

  it("shows a question's passages with citations and says no answer was generated", async () => {
    markAsDemo();
    const world = createWorld();
    await signedIn(world);
    world.server.documents.seed(TENANTS.a.id, { filename: "depot-handbook.md", trust: "clean" });
    world.server.rag.defaultModel = null; // the demo's API has no model route
    const { user } = renderApp(`/w/${TENANTS.a.slug}/ask`, world);
    // Before any question: the page says what it will and will not do.
    const intro = await screen.findByText(/^This demo is retrieval-only\. Ask a question to see/);
    expect(intro).toHaveTextContent(
      "No answer is generated, because no inference model is configured.",
    );
    expect(screen.queryByText(/Answers come only from this workspace's documents/)).toBeNull();
    expect(screen.getByText(/questions are saved to your conversation/)).toBeInTheDocument();
    expect(screen.queryByText(/answers are saved to your conversation/)).toBeNull();
    await user.type(await screen.findByLabelText("Your question"), "When does the depot open?");
    await user.click(screen.getByRole("button", { name: /^(Ask|Find sources)$/ }));

    const turn = await screen.findByRole("article", {
      name: "Question: When does the depot open?",
    });
    expect(
      await within(turn).findByText("Answer not generated — no inference model configured"),
    ).toBeInTheDocument();
    expect(turn).toHaveTextContent("This demo is retrieval-only.");
    expect(turn).toHaveTextContent(
      "They are excerpts from the documents, not an AI-generated answer",
    );
    expect(turn).toHaveTextContent("nothing was sent to a model provider");
    // No generated text, no model line, and nothing is presented as evidence for an answer.
    expect(within(turn).queryByTestId("generation")).toBeNull();
    expect(within(turn).queryByRole("button", { name: /Copy answer/i })).toBeNull();
    const panel = screen.getByRole("complementary", { name: "Sources" });
    expect(within(panel).getByText(/^Retrieved passages \(\d+\)$/)).toBeInTheDocument();
    expect(within(panel).queryByText(/Cited in the answer/)).toBeNull();
    expect(within(panel).getByRole("link", { name: /depot-handbook\.md/ })).toBeInTheDocument();
    // Nowhere on the page: a suggestion that a model, here or elsewhere, wrote something.
    expect(document.body).not.toHaveTextContent(/external (model )?provider|answers may come/i);
  });

  it("an ordinary installation without a model gets the same title and the operator hint", async () => {
    const world = createWorld();
    await signedIn(world);
    world.server.documents.seed(TENANTS.a.id, { filename: "a.md", trust: "clean" });
    world.server.rag.defaultModel = null;
    const { user } = renderApp(`/w/${TENANTS.a.slug}/ask`, world);
    await screen.findByText(/^Answers come only from this workspace's documents/);
    expect(screen.getByText(/answers are saved to your conversation/)).toBeInTheDocument();
    await user.type(await screen.findByLabelText("Your question"), "One?");
    await user.click(screen.getByRole("button", { name: /^(Ask|Find sources)$/ }));
    const turn = await screen.findByRole("article", { name: "Question: One?" });
    await within(turn).findByText("Answer not generated — no inference model configured");
    expect(turn).toHaveTextContent("An operator can configure a model route to enable answers.");
    expect(turn).not.toHaveTextContent("This demo is retrieval-only");
  });
});
