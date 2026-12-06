/**
 * The Ask page against the fake backend (which follows the RAG API's rules): every answer state,
 * citations and sources, trust warnings, the model selector, errors, Stop, "ask about this
 * document", recent questions, and isolation.
 */
import { screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it } from "vitest";
import type { QueryResponse } from "@/api/types";
import { createSessionChannel } from "@/auth/channel";
import { SessionCoordinator } from "@/auth/coordinator";
import { webLocksMutex } from "@/auth/mutex";
import { TokenStore } from "@/auth/tokenStore";
import { problemResponse, TENANTS } from "@/test/fakeBackend";
import { FAST_MODEL, QUALITY_MODEL } from "@/test/fakeRag";
import { createWorld, renderApp, signedIn, type World } from "@/test/renderApp";

const A = TENANTS.a.id;
const VIEWER = ["tenant:read", "members:read", "documents:read", "chat:use"];
type User = ReturnType<typeof renderApp>["user"];

async function world(): Promise<World> {
  const w = createWorld();
  await signedIn(w);
  return w;
}

async function askQuestion(user: User, text: string) {
  await user.type(await screen.findByLabelText("Your question"), text);
  await user.click(screen.getByRole("button", { name: /^(Ask|Find sources)$/ }));
}

const turn = (question: string) => screen.findByRole("article", { name: `Question: ${question}` });
const sources = () => screen.getByRole("complementary", { name: "Sources" });
const answered = (patch: Partial<QueryResponse["answer"]>) => ({
  response: (base: QueryResponse): QueryResponse => ({
    ...base,
    answer: { ...base.answer, ...patch },
  }),
});

describe("asking a question", () => {
  it("shows an answer with a clickable citation, its source and the model the backend reports", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "travel-policy.md", trust: "clean" });
    w.server.documents.seed(A, { filename: "handbook.md", trust: "clean" });
    const { user } = renderApp("/w/acme/ask", w);
    expect(await screen.findByRole("heading", { name: "Ask your documents" })).toBeInTheDocument();
    await askQuestion(user, "When is business class allowed?");

    const article = await turn("When is business class allowed?");
    expect(
      await within(article).findByText(/Business class is allowed on flights over six hours/),
    ).toBeInTheDocument();
    expect(within(article).getByTestId("generation")).toHaveTextContent(
      "Fast (fast) · local · 4.1 s",
    );
    expect(within(article).getByText(/^ref rag-req-/)).toBeInTheDocument();
    expect(w.server.rag.requests).toEqual([
      { question: "When is business class allowed?", limit: 5, mode: "answer" },
    ]);

    const panel = sources();
    const cited = within(panel).getByRole("region", { name: /Cited in the answer \(1\)/ });
    expect(
      within(cited).getByRole("link", { name: /handbook\.md|travel-policy\.md/ }),
    ).toBeInTheDocument();
    // The other passage is listed apart, and labelled as not evidence.
    expect(within(panel).getByText(/Also retrieved, not cited \(1\)/)).toBeInTheDocument();
    expect(within(panel).getByText(/Used 2 of 4 retrieved passages/)).toBeInTheDocument();

    await user.click(within(article).getByRole("button", { name: /^Source S1/ }));
    expect(
      within(panel)
        .getAllByRole("listitem")
        .find((li) => li.getAttribute("aria-current") === "true"),
    ).toHaveAttribute("id", "source-S1");
    void doc;
  });

  it("opens the cited document in the Knowledge Base and keeps the session when coming back", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "travel-policy.md" });
    const { user, router } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Policy?");
    await turn("Policy?");
    const link = await within(sources()).findByRole("link", { name: /travel-policy\.md/ });
    expect(link).toHaveAttribute("href", `/w/acme/knowledge/${doc.id}`);
    await user.click(link);
    expect(await screen.findByRole("dialog", { name: "travel-policy.md" })).toBeInTheDocument();
    await router.navigate(-1);
    expect(await turn("Policy?")).toBeInTheDocument();
  });

  it("validates the question and never submits twice", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.slowPaths = { "/v1/conversations": 300 };
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByRole("button", { name: "Ask" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Enter a question.");
    expect(w.server.rag.requests).toHaveLength(0);

    const box = screen.getByLabelText("Your question");
    expect(box).toHaveAttribute("maxlength", "2000");
    await user.type(box, "First?{Enter}");
    // While pending there is no Ask button, and Enter is ignored.
    expect(screen.queryByRole("button", { name: "Ask" })).toBeNull();
    await user.type(box, "Second?{Enter}");
    await within(await turn("First?")).findByTestId("generation");
    expect(w.server.rag.requests).toHaveLength(1);
    expect(box).toHaveValue("Second?"); // the unsent text is kept
  });

  it("renders model output as text, never as HTML", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.script = [
      answered({ text: '<img src=x onerror="alert(1)"> **bold** [S1]\n\n- item one\n- item two' }),
    ];
    const { user, container } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Q?");
    const article = await turn("Q?");
    expect(
      await within(article).findByText(/<img src=x onerror="alert\(1\)"> \*\*bold\*\*/),
    ).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    expect(within(article).getAllByRole("listitem")).toHaveLength(2);
  });
});

describe("answer states", () => {
  it("insufficient evidence: no answer is shown, and passages are not called evidence", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.script = [
      answered({ status: "insufficient_evidence", text: "The sources do not mention salaries." }),
    ];
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "What is the CEO's salary?");
    const article = await turn("What is the CEO's salary?");
    expect(
      await within(article).findByText("The documents don't contain enough to answer this"),
    ).toBeInTheDocument();
    expect(
      within(article).getByText(/Model note: The sources do not mention salaries\./),
    ).toBeInTheDocument();
    expect(within(article).getByRole("button", { name: "Rephrase" })).toBeInTheDocument();
    expect(within(article).queryByRole("button", { name: /^Source S/ })).toBeNull();
    const panel = sources();
    expect(within(panel).queryByText(/Cited in the answer/)).toBeNull();
    expect(
      within(panel).getByRole("region", { name: /Retrieved passages \(1\)/ }),
    ).toBeInTheDocument();
    expect(within(panel).getByText(/not evidence/)).toBeInTheDocument();
  });

  it("no evidence: says so and offers upload and rephrase", async () => {
    const w = await world();
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Anything?");
    const article = await turn("Anything?");
    expect(await within(article).findByText("No relevant documents found")).toBeInTheDocument();
    expect(within(article).getByRole("button", { name: "Upload documents" })).toBeInTheDocument();
    expect(
      within(sources()).getByText("No passages were found for this question."),
    ).toBeInTheDocument();
  });

  it("sources only: sends mode=retrieve and shows passages without an answer", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByLabelText("Sources only"));
    await askQuestion(user, "Find it");
    const article = await turn("Find it");
    expect(await within(article).findByText("Sources only")).toBeInTheDocument();
    expect(within(article).queryByTestId("generation")).toBeNull();
    expect(w.server.rag.requests[0]).toEqual({ question: "Find it", limit: 5, mode: "retrieve" });
  });

  it("no model configured, and local-only workspaces, show sources with the reason", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.defaultModel = null;
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "One?");
    expect(
      await within(await turn("One?")).findByText(
        "Answer not generated — no inference model configured",
      ),
    ).toBeInTheDocument();
    w.server.rag.script = [
      answered({
        status: "not_generated",
        text: null,
        reason: "external_inference_disabled",
        generation: null,
      }),
    ];
    await askQuestion(user, "Two?");
    expect(
      await within(await turn("Two?")).findByText("This workspace only uses local models"),
    ).toBeInTheDocument();
  });

  it("warns about unsupported sentences and about an answer that cites nothing", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.script = [
      answered({
        text: "Solid claim [S1]. Shaky claim [S1].",
        unsupported_sentences: ["Shaky claim [S1]."],
      }),
      {
        response: (base) => ({
          ...base,
          answer: { ...base.answer, text: "An answer with no label." },
          citations: base.citations.map((c) => ({ ...c, cited: false })),
        }),
      },
    ];
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "One?");
    const first = await turn("One?");
    expect(
      await within(first).findByText("1 sentence isn't clearly supported by its cited source"),
    ).toBeInTheDocument();
    expect(within(first).getByText("Shaky claim", { selector: "span" })).toHaveClass("underline");
    await askQuestion(user, "Two?");
    const second = await turn("Two?");
    expect(await within(second).findByText("This answer cites no sources")).toBeInTheDocument();
    expect(within(sources()).getByText(/doesn't cite any of the passages/)).toBeInTheDocument();
  });

  it("shows trust and screening warnings, and never a quarantined document", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "quarantined.md", trust: "quarantined" });
    w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Q?");
    await turn("Q?");
    const panel = sources();
    const card = (await within(panel).findByRole("link", { name: /notice\.md/ })).closest("li")!;
    expect(within(card).getByText("Flagged")).toBeInTheDocument();
    expect(
      within(card).getByText(/flagged at upload .* has not been reviewed/),
    ).toBeInTheDocument();
    expect(
      within(card).getByText(/Instruction-like text in this passage was withheld/),
    ).toBeInTheDocument();
    expect(within(card).queryByText("Approved")).toBeNull();
    expect(screen.queryByText(/quarantined\.md/)).toBeNull();
  });
});

describe("model selector", () => {
  it("lists Default and friendly tiers, and explains why Quality is unavailable", async () => {
    const w = await world();
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByRole("button", { name: "Model: Default. Change model" }));
    const menu = await screen.findByRole("menu");
    expect(within(menu).getByRole("menuitemradio", { name: /^Default/ })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(within(menu).getByRole("menuitemradio", { name: /^Fast/ })).toBeInTheDocument();
    expect(within(menu).getByRole("menuitemradio", { name: /^Quality/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(
      within(menu).getByText(/Not enabled for this workspace\. An owner or admin can enable/),
    ).toBeInTheDocument();
    expect(menu.textContent).not.toMatch(/llama3|qwen3/);
  });

  it("sends the chosen alias and shows the model the backend actually used", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.models = [FAST_MODEL, { ...QUALITY_MODEL, available: true }];
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByRole("button", { name: /^Model: Default/ }));
    await user.click(await screen.findByRole("menuitemradio", { name: /^Quality/ }));
    expect(screen.getByRole("button", { name: /^Model: Quality/ })).toBeInTheDocument();
    await askQuestion(user, "Q?");
    const article = await turn("Q?");
    expect(await within(article).findByTestId("generation")).toHaveTextContent(
      "Quality (quality) · local · 13.4 s",
    );
    expect(w.server.rag.requests[0]).toMatchObject({ model: "quality" });
    // Nothing about the choice is stored in the browser.
    expect(JSON.stringify(Object.entries(window.localStorage))).not.toContain("quality");
  });

  it("when the backend refuses Quality, nothing falls back: the user must choose", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    // The list says available, but the backend (authoritative) refuses.
    w.server.rag.models = [FAST_MODEL, { ...QUALITY_MODEL, available: true }];
    w.server.rag.script = [{ error: 403, code: "quality_models_not_enabled" }];
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByRole("button", { name: /^Model: Default/ }));
    await user.click(await screen.findByRole("menuitemradio", { name: /^Quality/ }));
    await askQuestion(user, "Q?");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Quality isn't enabled for this workspace");
    expect(w.server.rag.requests).toHaveLength(1);
    expect(screen.queryByTestId("generation")).toBeNull();
    await user.click(within(alert).getByRole("button", { name: "Ask with the default model" }));
    await waitFor(() => expect(screen.getByTestId("generation")).toHaveTextContent("Fast (fast)"));
    expect(w.server.rag.requests[1]).not.toHaveProperty("model");
  });

  it("works without the model list (failure, or a role without gateway:use)", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.overrides["GET /v1/llm/models"] = () => problemResponse(500);
    const first = renderApp("/w/acme/ask", w);
    await first.user.click(await screen.findByRole("button", { name: /^Model: Default/ }));
    expect(
      await screen.findByText(/Couldn't load the model list\. The default model still works\./),
    ).toBeInTheDocument();
    first.unmount();

    w.server.role = "viewer";
    w.server.permissions = VIEWER;
    const { user } = renderApp("/w/acme/ask", w);
    await screen.findByLabelText("Your question");
    expect(screen.queryByRole("button", { name: /^Model:/ })).toBeNull();
    await askQuestion(user, "Q?");
    // The alias comes from the response; there is no list to translate it into a tier name.
    expect(await within(await turn("Q?")).findByTestId("generation")).toHaveTextContent(
      "fast · local · 4.1 s",
    );
  });
});

describe("errors and stopping", () => {
  it("explains a provider timeout, keeps the question, shows the reference, and retries on request", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.script = [{ error: 504, code: "provider_timeout" }];
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Slow question?");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The model took too long to answer");
    expect(alert).not.toHaveTextContent(/Error$/);
    expect(screen.getByLabelText("Your question")).toHaveValue("Slow question?");
    await user.click(within(alert).getByText("Details"));
    expect(alert).toHaveTextContent("provider_timeout");
    expect(alert).toHaveTextContent(/Reference/);
    expect(w.server.calls.filter((c) => c.endsWith("/messages"))).toHaveLength(1);
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.getByTestId("generation")).toBeInTheDocument());
  });

  it("honours Retry-After on a concurrency limit", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.models = [FAST_MODEL, { ...QUALITY_MODEL, available: true }];
    w.server.rag.script = [{ error: 429, code: "quality_concurrency_limited", retryAfter: 30 }];
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByRole("button", { name: /^Model: Default/ }));
    await user.click(await screen.findByRole("menuitemradio", { name: /^Quality/ }));
    await askQuestion(user, "Q?");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("A Quality answer is already running");
    expect(
      await within(alert).findByRole("button", { name: /Try again in (29|30) s/ }),
    ).toBeDisabled();
    expect(within(alert).getByRole("button", { name: "Ask with the default model" })).toBeEnabled();
  });

  it("covers network failure, permission failure and an unknown server error", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.script = ["network", { error: 403 }, { error: 500 }];
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "One?");
    expect(await within(await turn("One?")).findByRole("alert")).toHaveTextContent(
      "Can't reach Orbyte",
    );
    await user.clear(screen.getByLabelText("Your question"));
    await askQuestion(user, "Two?");
    expect(await within(await turn("Two?")).findByRole("alert")).toHaveTextContent(
      "You don't have access",
    );
    await user.clear(screen.getByLabelText("Your question"));
    await askQuestion(user, "Three?");
    expect(await within(await turn("Three?")).findByRole("alert")).toHaveTextContent(
      "Something went wrong getting an answer",
    );
  });

  it("resets the picker when the chosen model no longer exists", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.rag.models = [FAST_MODEL, { ...QUALITY_MODEL, available: true }];
    const { user } = renderApp("/w/acme/ask", w);
    await user.click(await screen.findByRole("button", { name: /^Model: Default/ }));
    await user.click(await screen.findByRole("menuitemradio", { name: /^Quality/ }));
    w.server.rag.models = [FAST_MODEL]; // the operator removed the route
    await askQuestion(user, "Q?");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("That model is no longer available");
    await user.click(within(alert).getByRole("button", { name: "Choose a model" }));
    expect(await screen.findByRole("button", { name: /^Model: Default/ })).toBeInTheDocument();
  });

  it("Stop ends the wait, keeps the question, says the server may continue, and allows a new question", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.slowPaths = { "/v1/conversations": 10_000 };
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Long question?");
    const article = await turn("Long question?");
    expect(
      await within(article).findByText(/Searching your documents and writing an answer/),
    ).toBeInTheDocument();
    await user.click(within(article).getByRole("button", { name: "Stop" }));
    expect(
      await within(article).findByText(
        /Stopped\. Orbyte stopped waiting; the server may still finish/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Your question")).toHaveValue("Long question?");
    expect(within(article).queryByTestId("generation")).toBeNull();
    w.server.slowPaths = {};
    await user.clear(screen.getByLabelText("Your question"));
    await askQuestion(user, "Short question?");
    expect(
      await within(await turn("Short question?")).findByTestId("generation"),
    ).toBeInTheDocument();
  });
});

describe("asking about a document", () => {
  it("reads ?about=, verifies the document, explains the limit, and cleans the URL", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "travel-policy.md" });
    const { user, router } = renderApp(`/w/acme/ask?about=${doc.id}`, w);
    expect(
      await screen.findByText(/Orbyte searches every document in this workspace; it can't limit/),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "travel-policy.md" })).toHaveAttribute(
      "href",
      `/w/acme/knowledge/${doc.id}`,
    );
    await waitFor(() => expect(router.state.location.search).toBe(""));
    expect(screen.getByLabelText("Your question")).toHaveValue("In travel-policy.md, ");
    await user.type(
      screen.getByLabelText("Your question"),
      "when is business class allowed?{Enter}",
    );
    const article = await turn("In travel-policy.md, when is business class allowed?");
    expect(
      await within(article).findByText("This answer cites travel-policy.md."),
    ).toBeInTheDocument();
    // The request has no document filter: the API has none.
    expect(Object.keys(w.server.rag.requests[0]!).sort()).toEqual(["limit", "mode", "question"]);
  });

  it("rejects an invalid id and a document of another workspace", async () => {
    const w = await world();
    const foreign = w.server.documents.seed(TENANTS.b.id, { filename: "beta-secret.md" });
    const first = renderApp("/w/acme/ask?about=not-a-uuid", w);
    expect(await screen.findByText(/That document link isn't valid/)).toBeInTheDocument();
    await waitFor(() => expect(first.router.state.location.search).toBe(""));
    first.unmount();
    const { router } = renderApp(`/w/acme/ask?about=${foreign.id}`, w);
    expect(
      await screen.findByText(/That document doesn't exist in this workspace/),
    ).toBeInTheDocument();
    await waitFor(() => expect(router.state.location.search).toBe(""));
    expect(screen.queryByText(/beta-secret\.md/)).toBeNull();
  });
});

describe("recent questions and privacy", () => {
  it("lists this session's questions on the Overview, reopens them, and stores nothing", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    const { user, router } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "A very specific question about travel?");
    await within(await turn("A very specific question about travel?")).findByTestId("generation");
    await router.navigate("/w/acme");
    const heading = await screen.findByRole("heading", { name: "Recent questions (this session)" });
    const card = heading.closest("section")!;
    expect(within(card).getByText("Answered · 4.1 s")).toBeInTheDocument();
    const stored = JSON.stringify([
      Object.entries(window.localStorage),
      Object.entries(window.sessionStorage),
      document.cookie,
      window.location.href,
    ]);
    expect(stored).not.toContain("specific question");
    expect(stored).not.toContain("Business class");
    await user.click(
      within(card).getByRole("link", { name: "A very specific question about travel?" }),
    );
    expect(await turn("A very specific question about travel?")).toBeInTheDocument();
  });

  it("forgets questions and answers when the workspace changes", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "acme-doc.md" });
    const { user, router } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Acme-only question?");
    await within(await turn("Acme-only question?")).findByTestId("generation");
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
    expect(screen.queryByRole("heading", { name: "Recent questions (this session)" })).toBeNull();
    await router.navigate("/w/beta/ask");
    expect(await screen.findByRole("heading", { name: "Ask your documents" })).toBeInTheDocument();
    expect(screen.queryByText(/Acme-only question/)).toBeNull();
    expect(screen.queryByText(/acme-doc\.md/)).toBeNull();
    other.dispose();
  });

  it("forgets questions on sign-out", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Before logout?");
    await within(await turn("Before logout?")).findByTestId("generation");
    await user.click(screen.getByRole("button", { name: /Account menu/ }));
    await user.click(await screen.findByRole("menuitem", { name: "Log out" }));
    await screen.findByRole("heading", { name: "Sign in to your workspace" });
    await user.type(screen.getByLabelText("Email"), "user@example.test");
    await user.type(screen.getByLabelText("Password"), "correct horse battery");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(screen.queryByText(/Before logout/)).toBeNull();
  });

  it("has no serious or critical accessibility violations with an answer on screen", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    const { user, container } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Q?");
    await within(await turn("Q?")).findByTestId("generation");
    const result = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(
      result.violations.filter((v) => v.impact === "serious" || v.impact === "critical"),
    ).toEqual([]);
  });
});

describe("saved conversations (Phase 3)", () => {
  it("saves questions in one conversation, streams the answer, and titles it", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    const { user } = renderApp("/w/acme/ask", w);
    expect(
      await screen.findByText("New conversation · saved when you ask, visible only to you"),
    ).toBeInTheDocument();
    await askQuestion(user, "Is business class allowed?");
    expect(
      await within(await turn("Is business class allowed?")).findByTestId("generation"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Is business class allowed?", { selector: "span" }),
    ).toBeInTheDocument();
    await askQuestion(user, "And for short flights?");
    await within(await turn("And for short flights?")).findByTestId("generation");
    // One conversation on the server, holding both questions in order.
    expect(w.server.conversations.asked).toEqual([
      "Is business class allowed?",
      "And for short flights?",
    ]);
    expect(w.server.calls.filter((c) => c === "POST /v1/conversations")).toHaveLength(1);
  });

  it("starts a new conversation on request, and Sources only saves nothing", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "First?");
    await within(await turn("First?")).findByTestId("generation");
    await user.click(screen.getAllByRole("button", { name: "New conversation" })[0]!);
    expect(screen.queryByRole("article", { name: "Question: First?" })).toBeNull();
    await user.click(await screen.findByLabelText("Sources only"));
    await askQuestion(user, "Only sources?");
    await within(await turn("Only sources?")).findByText("Sources only");
    expect(w.server.conversations.asked).toEqual(["First?"]); // sources-only is not saved
    expect(w.server.calls.filter((c) => c === "POST /v1/rag/query")).toHaveLength(1);
  });

  it("reopens a saved conversation from History without passage text", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    const { user } = renderApp("/w/acme/ask", w);
    await askQuestion(user, "Saved question?");
    await within(await turn("Saved question?")).findByTestId("generation");
    await user.click(screen.getAllByRole("button", { name: "New conversation" })[0]!);
    await user.click(screen.getByRole("button", { name: "Open a saved conversation" }));
    await user.click(await screen.findByRole("menuitem", { name: /Saved question\?/ }));
    const reopened = await turn("Saved question?");
    expect(
      await within(reopened).findByText(/Business class is allowed on flights over six hours/),
    ).toBeInTheDocument();
    expect(await screen.findByText("Saved question?", { selector: "span" })).toBeInTheDocument();
  });
});
