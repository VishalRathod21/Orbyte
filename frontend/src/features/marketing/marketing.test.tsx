/**
 * The public landing page (G2.20): content, destinations, the mobile menu, session-aware
 * routing, and the motion helpers (scroll reveal, the preview sequence, reduced motion).
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { useRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TENANTS } from "@/test/fakeBackend";
import { createWorld, renderApp, signedIn } from "@/test/renderApp";
import { LANDING_TITLE } from "./LandingPage";
import { HERO_QUESTION } from "./HeroStage";
import { Reveal, usePlayOnView } from "./Reveal";

/** A controllable IntersectionObserver: tests decide when an element "enters the viewport". */
class FakeObserver {
  static instances: FakeObserver[] = [];
  readonly targets: Element[] = [];
  disconnected = false;
  constructor(readonly callback: IntersectionObserverCallback) {
    FakeObserver.instances.push(this);
  }
  observe(target: Element) {
    this.targets.push(target);
  }
  unobserve() {}
  disconnect() {
    this.disconnected = true;
  }
  enter() {
    this.callback(
      this.targets.map((target) => ({ target, isIntersecting: true }) as IntersectionObserverEntry),
      this as unknown as IntersectionObserver,
    );
  }
}

function withObserver() {
  FakeObserver.instances = [];
  vi.stubGlobal("IntersectionObserver", FakeObserver);
}

function withReducedMotion() {
  const original = window.matchMedia;
  vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
    ...original(query),
    matches: query.includes("prefers-reduced-motion"),
  }));
}

/** What the cloud demo's edge puts into every page (lib/publicDemo). */
function markAsCloudDemo() {
  const meta = document.createElement("meta");
  meta.name = "orbyte-public-demo";
  meta.content = "1";
  document.head.append(meta);
}

afterEach(() => {
  document.head.querySelectorAll('meta[name="orbyte-public-demo"]').forEach((m) => m.remove());
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("landing page", () => {
  it("says next to the agents section that approvals are not live in the public demo (A6)", async () => {
    renderApp("/");
    const agents = await screen.findByRole("heading", {
      level: 2,
      name: "Agents that show their work.",
    });
    const section = agents.closest("section");
    expect(section).not.toBeNull();
    const note = within(section as HTMLElement).getByRole("note", {
      name: "About approvals in the public demo",
    });
    expect(note).toHaveTextContent("Approvals are not available live in the public demo.");
    expect(note).toHaveTextContent("pre-recorded demonstration");
    expect(note).toHaveTextContent("qwen3:14b");
    const link = within(note).getByRole("link", {
      name: "Watch the pre-recorded approval demonstration",
    });
    expect(link).toHaveAttribute("href", "/demo/approval-demonstration.webm");
    expect(note).toHaveTextContent("not live");
    // The standard profile keeps its explanation; the cloud demo's wording is not shown.
    expect(note).toHaveTextContent("The public demo runs only the small llama3.2:3b model");
    expect(note).not.toHaveTextContent("No inference model runs");
    expect(note).not.toHaveTextContent("retrieval-only");
  });

  it("says in the cloud demo that no model runs there, and never that llama3.2:3b does", async () => {
    markAsCloudDemo();
    renderApp("/");
    const agents = await screen.findByRole("heading", {
      level: 2,
      name: "Agents that show their work.",
    });
    const note = within(agents.closest("section") as HTMLElement).getByRole("note", {
      name: "About approvals in the public demo",
    });
    expect(note).toHaveTextContent("Approvals are not available live in the public demo.");
    expect(note).toHaveTextContent("No inference model runs in this public demo.");
    expect(note).toHaveTextContent("It is retrieval-only");
    expect(note).toHaveTextContent("no agent runs, no tool is called");
    expect(note).toHaveTextContent("pre-recorded walkthrough made on a separate workstation");
    expect(note).toHaveTextContent("It is not a live run of this demo.");
    expect(
      within(note).getByRole("link", { name: "Watch the pre-recorded approval demonstration" }),
    ).toHaveAttribute("href", "/demo/approval-demonstration.webm");
    expect(note).toHaveTextContent("not live");
    // Regression (final pre-commit review, D1): no model is named as running, in the notice or
    // anywhere else on the page a demo visitor lands on.
    expect(note).not.toHaveTextContent(/runs only/i);
    expect(note).not.toHaveTextContent(/llama|qwen/i);
    expect(document.body).not.toHaveTextContent(/llama\s*3\.2|llama3\.2|3b model/i);
  });

  it("shows the public page to an anonymous visitor at / without calling the API", async () => {
    const { world, router } = renderApp("/");
    const h1 = await screen.findByRole("heading", { level: 1 });
    // One sentence, two lines; the second line carries the accent (G3.6).
    expect(h1).toHaveTextContent("Answers grounded in your knowledge.");
    expect(within(h1).getByText("in your knowledge.")).toHaveClass("text-accent");
    expect(router.state.location.pathname).toBe("/");
    expect(document.title).toBe(LANDING_TITLE);
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
    for (const name of [
      "From your documents to answers you can check.",
      "Every document accounted for.",
      "Agents that show their work.",
      "Built so your knowledge stays yours.",
      "Runs on software you control",
      "Experience Orbyte today.",
    ]) {
      expect(screen.getByRole("heading", { level: 2, name })).toBeInTheDocument();
    }
    // Four features, four stages, three answer outcomes.
    expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(4 + 4 + 3);
    // The security facts are a description list.
    expect(screen.getAllByRole("term").length).toBe(5);
    // Only software Nexus really runs on is named, as text, never as a logo.
    const runsOn = screen
      .getByRole("heading", { level: 2, name: "Runs on software you control" })
      .closest("section")!;
    expect(runsOn.querySelector("img, svg")).toBeNull();
    for (const name of ["Ollama", "PostgreSQL", "Qdrant", "FastEmbed", "Groq", "Gemini"]) {
      expect(within(runsOn).getByText(name)).toBeInTheDocument();
    }
    expect(world.server.calls).toEqual([]); // nothing was asked of the backend
  });

  it("sends its calls to action to the existing sign-up and sign-in routes", async () => {
    renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    const started = screen.getAllByRole("link", { name: "Get started" });
    expect(started.length).toBeGreaterThanOrEqual(3); // header, hero, final section (+ footer)
    for (const link of started) expect(link).toHaveAttribute("href", "/signup");
    const signIn = screen.getAllByRole("link", { name: "Sign in" });
    expect(signIn.length).toBeGreaterThanOrEqual(2);
    for (const link of signIn) expect(link).toHaveAttribute("href", "/login");
    expect(screen.getByRole("link", { name: "Explore the product" })).toHaveAttribute(
      "href",
      "#product",
    );
    const nav = screen.getAllByRole("navigation", { name: "Main" })[0]!;
    expect(
      within(nav)
        .getAllByRole("link")
        .map((a) => [a.textContent, a.getAttribute("href")]),
    ).toEqual([
      ["Product", "#product"],
      ["Features", "#features"],
      ["How it works", "#how-it-works"],
      ["Security", "#security"],
    ]);
    for (const id of ["product", "features", "how-it-works", "security", "integrations", "main"]) {
      expect(document.getElementById(id), id).not.toBeNull();
    }
  });

  it("navigates from the page into sign-up and sign-in", async () => {
    const { user, router } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    await user.click(screen.getAllByRole("link", { name: "Get started" })[0]!);
    await waitFor(() => expect(router.state.location.pathname).toBe("/signup"));
    await act(() => router.navigate("/"));
    await user.click((await screen.findAllByRole("link", { name: "Sign in" }))[0]!);
    await screen.findByRole("heading", { name: "Sign in to your workspace" });
    expect(document.title).not.toBe(LANDING_TITLE); // the title is restored on leaving
  });

  it("sends a signed-in visitor at / to their workspace", async () => {
    const world = createWorld();
    await signedIn(world);
    const { router } = renderApp("/", world);
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(router.state.location.pathname).toBe(`/w/${TENANTS.a.slug}`);
  });

  it("offers a signed-in visitor their workspace at /home, and never sign-in or sign-up", async () => {
    const world = createWorld();
    await signedIn(world);
    renderApp("/home", world);
    const open = await screen.findAllByRole("link", { name: "Open workspace" });
    for (const link of open) expect(link).toHaveAttribute("href", `/w/${TENANTS.a.slug}`);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Answers grounded");
    expect(screen.queryByRole("link", { name: "Sign in" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Get started" })).toBeNull();
  });

  it("keeps protected routes protected", async () => {
    const { router } = renderApp("/w/acme/settings/members");
    await screen.findByRole("heading", { name: "Sign in to your workspace" });
    expect(router.state.location.pathname).toBe("/login");
  });

  it("has an accessible mobile menu: opens as a dialog, Escape closes, focus returns", async () => {
    const { user } = renderApp("/");
    const trigger = await screen.findByRole("button", { name: "Open menu" });
    await user.click(trigger);
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog)
        .getAllByRole("link")
        .map((a) => a.textContent),
    ).toEqual(["Product", "Features", "How it works", "Security", "Get started", "Sign in"]);
    expect(dialog.contains(document.activeElement)).toBe(true);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(trigger).toHaveFocus();
    // Choosing a section closes the menu.
    await user.click(trigger);
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("link", { name: "Security" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("switches between the dark and light themes from the header", async () => {
    const { user } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    const banner = screen.getByRole("banner");
    await user.click(within(banner).getByRole("button", { name: "Switch to light theme" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    await user.click(within(banner).getByRole("button", { name: "Switch to dark theme" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });

  it("describes the hero's product stage to screen readers and hides the drawing", async () => {
    renderApp("/");
    const stage = await screen.findByTestId("hero-window");
    const scene = stage.closest('[aria-hidden="true"]');
    expect(scene).not.toBeNull();
    expect(scene!.querySelector("a, button, input, [tabindex]")).toBeNull();
    const figure = stage.closest("figure")!;
    expect(within(figure).getByText(/Illustration of Orbyte with sample data/)).toHaveTextContent(
      HERO_QUESTION,
    );
    expect(Array.from(stage.querySelectorAll(".mk-evidence")).map((el) => el.textContent)).toEqual([
      "opens at 07:30 on weekdays and closes at 18:00",
    ]);
  });

  it("labels the hero as an illustration and offers Replay, shown once on the page", async () => {
    renderApp("/");
    const stage = await screen.findByTestId("hero-window");
    const figure = stage.closest("figure")!;
    // The visible honesty note and the Replay button moved here from the Product section (G3.6).
    expect(
      within(figure).getByText(/Illustration with sample data, built from the real interface/),
    ).toBeVisible();
    expect(within(figure).getByRole("button", { name: "Replay" })).toBeInTheDocument();
    // The Ask example appears once: the duplicate specimen in the Product section is gone.
    expect(screen.queryByTestId("product-preview")).toBeNull();
    expect(screen.getAllByRole("button", { name: "Replay" })).toHaveLength(1);
    // The rim light is decoration inside the hidden scene.
    expect(figure.querySelector('[aria-hidden="true"] svg.mk-rim')).not.toBeNull();
  });

  it("drops the repeated proof strip and the repeated claims", async () => {
    renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByText("Self-hosted")).toBeNull();
    expect(screen.queryAllByText(/a citation on every claim/)).toHaveLength(0);
    expect(screen.getByText(/Every claim cites the passage it came from/)).toBeInTheDocument();
  });

  it("describes the flow diagram, hides the decorative drawings, and lists the stages", async () => {
    const { container } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    expect(
      screen.getByText(/^Diagram: five documents in a workspace flow into Orbyte/),
    ).toBeInTheDocument();
    // Every drawing is decoration (its content is in text nearby) and hidden from assistive
    // technology; lighting is CSS, so no SVG carries images, filters or gradients.
    for (const svg of container.querySelectorAll("main svg")) {
      expect(svg.closest('[aria-hidden="true"]') ?? svg.getAttribute("aria-hidden")).toBeTruthy();
      expect(svg.querySelector("image, filter, linearGradient, radialGradient")).toBeNull();
    }
    const stages = screen
      .getAllByRole("heading", { level: 3 })
      .map((h) => h.textContent)
      .filter((t) =>
        [
          "Internal documents",
          "Knowledge processing",
          "Intelligent retrieval",
          "Evidence-backed answers",
        ].includes(t!),
      );
    expect(stages).toEqual([
      "Internal documents",
      "Knowledge processing",
      "Intelligent retrieval",
      "Evidence-backed answers",
    ]);
  });

  it("has no serious accessibility violation and makes no unverifiable claim", async () => {
    const { container } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    const result = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(
      result.violations
        .filter((v) => v.impact === "serious" || v.impact === "critical")
        .map((v) => v.id),
    ).toEqual([]);
    // The A6 notice (README 15.12/15.13) has to name the public demo to say what it CANNOT do.
    // It is the only place the word may appear: the rest of the page is scanned as before.
    const notice = within(container).getByRole("note", {
      name: "About approvals in the public demo",
    });
    const text = (container.textContent ?? "").replace(notice.textContent ?? "", "");
    expect(text).not.toContain("Approvals are not available live");
    for (const claim of [
      /100\s?%/,
      /zero risk/i,
      /SOC ?2/i,
      /ISO ?27001/i,
      /GDPR/i,
      /HIPAA/i,
      /trusted by/i,
      /customers/i,
      /\bfree\b/i,
      /pricing/i,
      /\bdemo\b/i,
      /10k/i,
    ]) {
      expect(text).not.toMatch(claim);
    }
    expect(text).toContain("It holds no compliance certification");
  });
});

describe("scroll reveal", () => {
  it("hides an element until it enters the viewport, then shows it once", () => {
    withObserver();
    render(
      <Reveal index={2} data-testid="r">
        content
      </Reveal>,
    );
    const element = screen.getByTestId("r");
    expect(element.dataset.reveal).toBe("pending");
    expect(element.style.getPropertyValue("--mk-i")).toBe("2"); // the stagger position
    const observer = FakeObserver.instances[0]!;
    act(() => observer.enter());
    expect(element.dataset.reveal).toBe("shown");
    expect(observer.disconnected).toBe(true); // it never hides again
  });

  it("never hides anything when the visitor prefers reduced motion", () => {
    withObserver();
    withReducedMotion();
    render(<Reveal data-testid="r">content</Reveal>);
    expect(screen.getByTestId("r").dataset.reveal).toBeUndefined();
    expect(FakeObserver.instances).toHaveLength(0);
  });

  it("never hides anything when the browser can't observe the viewport", () => {
    vi.stubGlobal("IntersectionObserver", undefined);
    render(<Reveal data-testid="r">content</Reveal>);
    expect(screen.getByTestId("r").dataset.reveal).toBeUndefined();
  });

  it("leaves the whole landing page visible without motion", async () => {
    withObserver();
    withReducedMotion();
    const { container } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    expect(container.querySelectorAll("[data-reveal]")).toHaveLength(0);
    expect(screen.getByTestId("hero-window").dataset.play).toBeUndefined();
  });
});

describe("product preview sequence", () => {
  function Harness() {
    const ref = useRef<HTMLDivElement>(null);
    const replay = usePlayOnView(ref);
    return (
      <>
        <div ref={ref} data-testid="p" />
        <button onClick={replay}>Replay</button>
      </>
    );
  }

  it("starts once when the preview is in view, and can be replayed", () => {
    withObserver();
    render(<Harness />);
    const element = screen.getByTestId("p");
    expect(element.dataset.play).toBeUndefined(); // at rest: the final state, no animation
    act(() => FakeObserver.instances[0]!.enter());
    expect(element.dataset.play).toBe("true");
    expect(FakeObserver.instances[0]!.disconnected).toBe(true);
    act(() => screen.getByRole("button", { name: "Replay" }).click());
    expect(element.dataset.play).toBe("true");
  });

  it("does not start, or replay, with reduced motion", () => {
    withObserver();
    withReducedMotion();
    render(<Harness />);
    act(() => screen.getByRole("button", { name: "Replay" }).click());
    expect(screen.getByTestId("p").dataset.play).toBeUndefined();
  });

  it("plays on the real page and marks every landing section for reveal", async () => {
    withObserver();
    const { container } = renderApp("/");
    await screen.findByRole("heading", { level: 1 });
    expect(container.querySelectorAll('[data-reveal="pending"]').length).toBeGreaterThan(20);
    act(() => FakeObserver.instances.forEach((observer) => observer.enter()));
    expect(container.querySelectorAll('[data-reveal="pending"]')).toHaveLength(0);
    expect(screen.getByTestId("hero-window").dataset.play).toBe("true");
  });
});
