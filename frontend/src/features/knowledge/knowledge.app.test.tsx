/**
 * Knowledge Base and Overview against the fake backend (which enforces the backend's document
 * rules): list states, upload, polling, review, document actions, permissions and workspace
 * isolation. The real routes, guards, shell and session runtime are rendered.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { createSessionChannel } from "@/auth/channel";
import { SessionCoordinator } from "@/auth/coordinator";
import { webLocksMutex } from "@/auth/mutex";
import { TokenStore } from "@/auth/tokenStore";
import { problemResponse, TENANTS } from "@/test/fakeBackend";
import { createWorld, renderApp, signedIn, type World } from "@/test/renderApp";

const A = TENANTS.a.id;
const MEMBER = [
  "tenant:read",
  "members:read",
  "documents:read",
  "documents:write",
  "chat:use",
  "gateway:use",
];
const VIEWER = ["tenant:read", "members:read", "documents:read", "chat:use"];

async function world(): Promise<World> {
  const w = createWorld();
  await signedIn(w);
  return w;
}

const listCalls = (w: World) => w.server.calls.filter((c) => c === "GET /v1/documents").length;
const pause = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function openRowMenu(user: ReturnType<typeof renderApp>["user"], filename: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${filename}` }));
  return screen.findByRole("menu");
}

describe("Knowledge Base: document list", () => {
  it("shows the workspace's real documents with status and trust", async () => {
    const w = await world();
    w.server.documents.seed(A, {
      filename: "policy.md",
      status: "ready",
      trust: "clean",
      size: 4300,
    });
    w.server.documents.seed(A, { filename: "notice.md", status: "ready", trust: "flagged" });
    w.server.documents.seed(A, {
      filename: "old.txt",
      status: "failed",
      errorCode: "too_many_chunks",
    });
    w.server.documents.seed(TENANTS.b.id, { filename: "other-workspace.md" });
    renderApp("/w/acme/knowledge", w);
    const table = await screen.findByRole("table");
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((r) => within(r).getByRole("link").textContent)).toEqual([
      "old.txt",
      "notice.md",
      "policy.md",
    ]);
    expect(within(rows[2]!).getByText("4.2 KB")).toBeInTheDocument();
    expect(within(rows[2]!).getByText("Ready")).toBeInTheDocument();
    expect(within(rows[2]!).getByText("Clean")).toBeInTheDocument();
    expect(within(rows[1]!).getByText("Flagged")).toBeInTheDocument();
    expect(within(rows[0]!).getByText("Failed")).toBeInTheDocument();
    expect(
      within(rows[0]!).getByRole("button", { name: "The document is too large to index." }),
    ).toBeInTheDocument();
    expect(screen.queryByText("other-workspace.md")).toBeNull();
    expect(screen.getByTestId("doc-count")).toHaveTextContent("Showing 3 of 3 loaded");
  });

  it("shows an empty state with an upload action, and none for roles that can't upload", async () => {
    const w = await world();
    const first = renderApp("/w/acme/knowledge", w);
    expect(await screen.findByRole("heading", { name: "No documents yet" })).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /Upload documents/ }).length).toBeGreaterThan(0);
    first.unmount();
    w.server.role = "viewer";
    w.server.permissions = VIEWER;
    renderApp("/w/acme/knowledge", w);
    expect(await screen.findByRole("heading", { name: "No documents yet" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Upload documents/ })).toBeNull();
  });

  it("shows an error with retry and no fabricated rows when the API fails", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "real.md" });
    w.server.overrides["GET /v1/documents?limit=50"] = () => problemResponse(500);
    const { user } = renderApp("/w/acme/knowledge", w);
    expect(await screen.findByText("Couldn't load documents")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByTestId("doc-count")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("link", { name: "real.md" })).toBeInTheDocument();
  });

  it("filters by trust on the server and by name over loaded documents", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "alpha.md", trust: "clean" });
    w.server.documents.seed(A, { filename: "beta.md", trust: "flagged" });
    const { user, router } = renderApp("/w/acme/knowledge", w);
    await screen.findByRole("link", { name: "alpha.md" });
    await user.selectOptions(screen.getByLabelText("Trust"), "flagged");
    await waitFor(() => expect(screen.queryByRole("link", { name: "alpha.md" })).toBeNull());
    expect(screen.getByRole("link", { name: "beta.md" })).toBeInTheDocument();
    expect(router.state.location.search).toBe("?trust=flagged");
    expect(Object.keys(w.server.received)).toContain("/v1/documents?limit=50&trust=flagged");

    await user.type(screen.getByLabelText("Filter loaded documents by name"), "zzz");
    expect(
      await screen.findByRole("heading", { name: "No documents match these filters" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByRole("link", { name: "alpha.md" })).toBeInTheDocument();
  });

  it("loads more pages with the cursor and labels partial counts honestly", async () => {
    const w = await world();
    for (let i = 0; i < 60; i += 1) w.server.documents.seed(A, { filename: `doc-${i}.md` });
    const { user } = renderApp("/w/acme/knowledge", w);
    await screen.findByRole("table");
    expect(screen.getByTestId("doc-count")).toHaveTextContent("Showing 50 of ≥ 50 loaded");
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() =>
      expect(screen.getByTestId("doc-count")).toHaveTextContent("Showing 60 of 60 loaded"),
    );
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });
});

describe("Knowledge Base: upload", () => {
  it("uploads valid files, rejects invalid ones, and shows the new document as queued, not ready", async () => {
    const w = await world();
    renderApp("/w/acme/knowledge", w);
    // Files can also arrive by drag and drop, which ignores the input's accept list.
    const user = userEvent.setup({ applyAccept: false });
    await screen.findByRole("heading", { name: "No documents yet" });
    await user.click(screen.getAllByRole("button", { name: /Upload documents/ })[0]!);
    const dialog = await screen.findByRole("dialog", { name: "Upload documents" });
    await user.upload(within(dialog).getByLabelText("Choose files to upload"), [
      new File(["# Handbook"], "handbook.md"),
      new File(["%PDF"], "scan.pdf"),
    ]);
    const uploads = within(dialog).getByRole("list", { name: "Uploads" });
    expect(
      await within(uploads).findByText("Uploaded · Queued for processing"),
    ).toBeInTheDocument();
    expect(within(uploads).getByText(/Unsupported type \(\.pdf\)/)).toBeInTheDocument();
    expect(w.server.documents.uploads).toEqual([
      { filename: "handbook.md", contentType: "text/markdown", size: 10 },
    ]);
    await user.click(within(dialog).getByRole("button", { name: "Done" }));
    const row = (await screen.findByRole("link", { name: "handbook.md" })).closest("tr")!;
    expect(within(row).getByText("Queued")).toBeInTheDocument();
    expect(within(row).queryByText("Ready")).toBeNull();
  });

  it("reports a failed upload with a retry, and nothing appears in the table", async () => {
    const w = await world();
    w.server.documents.uploadScript = [503];
    const { user } = renderApp("/w/acme/knowledge", w);
    await screen.findByRole("heading", { name: "No documents yet" });
    await user.click(screen.getAllByRole("button", { name: /Upload documents/ })[0]!);
    const dialog = await screen.findByRole("dialog", { name: "Upload documents" });
    await user.upload(
      within(dialog).getByLabelText("Choose files to upload"),
      new File(["x"], "a.txt"),
    );
    expect(
      await within(dialog).findByText("Storage unavailable. Retry shortly."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "a.txt" })).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Retry" }));
    expect(await within(dialog).findByText("Uploaded · Queued for processing")).toBeInTheDocument();
  });
});

describe("Knowledge Base: processing status", () => {
  it("polls while a document is processing, shows the result, then stops polling", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "handbook.md", status: "pending" });
    renderApp("/w/acme/knowledge", w);
    const row = (await screen.findByRole("link", { name: "handbook.md" })).closest("tr")!;
    expect(within(row).getByText("Queued")).toBeInTheDocument();
    w.server.documents.advance(doc.id, "processing");
    await waitFor(() => expect(within(row).getByText("Processing")).toBeInTheDocument(), {
      timeout: 4000,
    });
    w.server.documents.advance(doc.id, "ready", { trust: "flagged" });
    await waitFor(() => expect(within(row).getByText("Ready")).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(within(row).getByText("Flagged")).toBeInTheDocument();
    // The review count follows without a reload.
    await waitFor(() => expect(screen.getByLabelText("1 flagged")).toBeInTheDocument());
    await pause(300);
    const settled = listCalls(w);
    await pause(2600); // longer than the fast polling interval
    expect(listCalls(w)).toBe(settled);
  }, 15_000);

  it("does not poll when nothing is processing", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "done.md", status: "ready" });
    w.server.documents.seed(A, { filename: "broken.md", status: "failed" });
    renderApp("/w/acme/knowledge", w);
    await screen.findByRole("link", { name: "done.md" });
    await pause(200);
    const before = listCalls(w);
    await pause(2600);
    expect(listCalls(w)).toBe(before);
  }, 10_000);

  it("offers retry for a failed document and returns it to the queue", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "broken.md", status: "failed" });
    const { user } = renderApp("/w/acme/knowledge", w);
    const menu = await openRowMenu(user, "broken.md");
    expect(within(menu).queryByRole("menuitem", { name: "Re-index" })).toBeNull();
    await user.click(within(menu).getByRole("menuitem", { name: "Retry processing" }));
    expect(
      (await screen.findAllByText("Processing restarted for broken.md."))[0],
    ).toBeInTheDocument();
    expect(w.server.documents.get(doc.id)?.ingestion?.status).toBe("pending");
  });
});

describe("trust review", () => {
  it("lists flagged documents; approving asks first, then updates the queue and the document", async () => {
    const w = await world();
    const flagged = w.server.documents.seed(A, {
      filename: "notice.md",
      trust: "flagged",
      findings: 2,
    });
    w.server.documents.seed(A, { filename: "clean.md", trust: "clean" });
    const { user } = renderApp("/w/acme/knowledge/review", w);
    const queue = await screen.findByRole("list", { name: "Flagged documents" });
    expect(within(queue).getByText("notice.md")).toBeInTheDocument();
    expect(within(queue).getByText("2 instruction-like sentences in 1 chunk")).toBeInTheDocument();
    expect(within(queue).queryByText("clean.md")).toBeNull();

    await user.click(within(queue).getByRole("button", { name: "Approve notice.md" }));
    const confirm = await screen.findByRole("dialog", { name: "Approve notice.md?" });
    expect(w.server.documents.get(flagged.id)?.trust?.level).toBe("flagged"); // nothing sent yet
    await user.click(within(confirm).getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("heading", { name: "Nothing to review" })).toBeInTheDocument();
    expect(w.server.documents.get(flagged.id)?.trust?.level).toBe("approved");
    expect(
      screen.getAllByText("Approved notice.md. It can be used in answers.")[0],
    ).toBeInTheDocument();
  });

  it("quarantines from the queue; the document moves to Quarantined and can be approved there", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    const { user } = renderApp("/w/acme/knowledge/review", w);
    await user.click(await screen.findByRole("button", { name: "Quarantine notice.md" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Quarantine notice.md?" })).getByRole(
        "button",
        { name: "Quarantine" },
      ),
    );
    await screen.findByRole("heading", { name: "Nothing to review" });
    expect(w.server.documents.get(doc.id)?.trust?.level).toBe("quarantined");
    await user.click(screen.getByRole("tab", { name: "Quarantined" }));
    const list = await screen.findByRole("list", { name: "Quarantined documents" });
    expect(within(list).getByText("notice.md")).toBeInTheDocument();
    expect(within(list).queryByRole("button", { name: /Quarantine/ })).toBeNull(); // not an allowed transition
    expect(within(list).getByRole("button", { name: "Approve notice.md" })).toBeInTheDocument();
  });

  it("supports the keyboard: A opens the approve confirmation for the selected row", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "second.md", trust: "flagged" });
    w.server.documents.seed(A, { filename: "first.md", trust: "flagged" });
    const { user } = renderApp("/w/acme/knowledge/review", w);
    await screen.findByRole("list", { name: "Flagged documents" });
    await user.keyboard("j");
    await user.keyboard("a");
    expect(await screen.findByRole("dialog", { name: "Approve second.md?" })).toBeInTheDocument();
  });

  it("offers only transitions the backend allows: a clean document can be quarantined, never approved", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "clean.md", trust: "clean" });
    const { user } = renderApp("/w/acme/knowledge", w);
    const menu = await openRowMenu(user, "clean.md");
    expect(within(menu).getByRole("menuitem", { name: "Quarantine…" })).toBeInTheDocument();
    expect(within(menu).queryByRole("menuitem", { name: "Approve…" })).toBeNull();
  });

  it("tells an admin that only an owner can approve a quarantined document, and changes nothing", async () => {
    const w = await world();
    w.server.role = "admin";
    w.server.permissions = w.server.permissions.filter((p) => p !== "tenant:transfer_ownership");
    const doc = w.server.documents.seed(A, { filename: "notice.md", trust: "quarantined" });
    const { user } = renderApp("/w/acme/knowledge/review", w);
    await user.click(await screen.findByRole("tab", { name: "Quarantined" }));
    await user.click(await screen.findByRole("button", { name: "Approve notice.md" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Approve" }));
    expect(
      (await screen.findAllByText("Only a workspace owner can approve a quarantined document."))[0],
    ).toBeInTheDocument();
    expect(w.server.documents.get(doc.id)?.trust?.level).toBe("quarantined");
  });

  it("hides review from roles without tenant:update, and the route answers 403", async () => {
    const w = await world();
    w.server.role = "member";
    w.server.permissions = MEMBER;
    w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    const first = renderApp("/w/acme/knowledge", w);
    const menu = await openRowMenu(first.user, "notice.md");
    expect(within(menu).queryByRole("menuitem", { name: /Approve|Quarantine/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /^Review/ })).toBeNull();
    first.unmount();
    renderApp("/w/acme/knowledge/review", w);
    expect(await screen.findByRole("heading", { name: "No access" })).toBeInTheDocument();
    expect(screen.queryByText("notice.md")).toBeNull();
  });

  it("reports a refused review (the backend is authoritative) and changes nothing", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    const { user } = renderApp("/w/acme/knowledge/review", w);
    await screen.findByRole("list", { name: "Flagged documents" });
    w.server.permissions = MEMBER; // the role was reduced after the page loaded
    await user.click(screen.getByRole("button", { name: "Approve notice.md" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Approve notice.md?" })).getByRole(
        "button",
        { name: "Approve" },
      ),
    );
    expect(
      (await screen.findAllByText("Couldn't update the review status"))[0],
    ).toBeInTheDocument();
    expect(screen.getAllByText("You don't have access to this.")[0]).toBeInTheDocument();
    expect(w.server.documents.get(doc.id)?.trust?.level).toBe("flagged");
  });

  it("handles a review that lost a race (409) by explaining and refreshing", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    const { user } = renderApp("/w/acme/knowledge/review", w);
    await screen.findByRole("list", { name: "Flagged documents" });
    // Another reviewer approves it first.
    w.server.documents.advance(doc.id, "ready", { trust: "clean" });
    await user.click(screen.getByRole("button", { name: "Quarantine notice.md" }));
    w.server.overrides[`POST /v1/documents/${doc.id}/trust`] = () =>
      problemResponse(409, { code: "trust_transition_not_allowed" });
    await user.click(
      within(await screen.findByRole("dialog", { name: "Quarantine notice.md?" })).getByRole(
        "button",
        { name: "Quarantine" },
      ),
    );
    expect(
      (
        await screen.findAllByText("This document's review status changed. The list was refreshed.")
      )[0],
    ).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Nothing to review" })).toBeInTheDocument();
  });
});

describe("document detail and actions", () => {
  it("opens the detail panel with API metadata and an honest preview notice", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "policy.md", trust: "clean", size: 4300 });
    const { user, router } = renderApp("/w/acme/knowledge", w);
    await user.click(await screen.findByRole("link", { name: "policy.md" }));
    const panel = await screen.findByRole("dialog", { name: "policy.md" });
    expect(router.state.location.pathname).toBe(`/w/acme/knowledge/${doc.id}`);
    expect(within(panel).getByText("text/markdown")).toBeInTheDocument();
    expect(within(panel).getByText("4.2 KB")).toBeInTheDocument();
    expect(within(panel).getByText("You")).toBeInTheDocument();
    expect(within(panel).getByText("0 instruction-like sentences")).toBeInTheDocument();
    expect(
      within(panel).getByText("Previewing document text isn't available yet."),
    ).toBeInTheDocument();

    await user.click(within(panel).getByRole("button", { name: "Check index" }));
    expect(await within(panel).findByText("Complete")).toBeInTheDocument();
    expect(within(panel).getByText("3 of 3 chunks indexed")).toBeInTheDocument();
    expect(within(panel).getByText("fake-hash-v1")).toBeInTheDocument();

    await user.click(within(panel).getByRole("button", { name: "Close details" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/acme/knowledge"));
  });

  it("explains a missing or deleted document instead of showing stale data", async () => {
    const w = await world();
    renderApp("/w/acme/knowledge/d0000000-0000-4000-8000-00000000ffff", w);
    expect(
      await screen.findByRole("heading", { name: "This document doesn't exist" }),
    ).toBeInTheDocument();
  });

  it("re-indexes a ready document without changing its trust, and reports a refused queue", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "notice.md", trust: "flagged" });
    w.server.documents.indexState[doc.id] = "partial";
    const { user } = renderApp(`/w/acme/knowledge/${doc.id}`, w);
    const panel = await screen.findByRole("dialog", { name: "notice.md" });
    await user.click(within(panel).getByRole("button", { name: "Check index" }));
    expect(await within(panel).findByText("Partial")).toBeInTheDocument();
    await user.click(within(panel).getByRole("button", { name: "Re-index" }));
    expect((await screen.findAllByText("Re-index queued for notice.md."))[0]).toBeInTheDocument();
    expect(w.server.documents.get(doc.id)?.trust?.level).toBe("flagged");
    await waitFor(() => expect(within(panel).getByText("Complete")).toBeInTheDocument());

    w.server.documents.brokerUp = false;
    await user.click(within(panel).getByRole("button", { name: "Re-index" }));
    expect((await screen.findAllByText("The re-index couldn't be queued"))[0]).toBeInTheDocument();
  });

  it("does not offer re-index before processing finishes, and reports a 409", async () => {
    const w = await world();
    const pending = w.server.documents.seed(A, { filename: "new.md", status: "pending" });
    const ready = w.server.documents.seed(A, { filename: "ready.md" });
    const { user } = renderApp(`/w/acme/knowledge/${pending.id}`, w);
    const panel = await screen.findByRole("dialog", { name: "new.md" });
    expect(within(panel).queryByRole("button", { name: "Re-index" })).toBeNull();
    expect(
      within(panel).getByText("Re-index is available when processing is complete."),
    ).toBeInTheDocument();
    await user.click(within(panel).getByRole("button", { name: "Close details" }));
    w.server.overrides[`POST /v1/documents/${ready.id}/reindex`] = () =>
      problemResponse(409, { code: "reindex_not_allowed" });
    const menu = await openRowMenu(user, "ready.md");
    await user.click(within(menu).getByRole("menuitem", { name: "Re-index" }));
    expect(
      (await screen.findAllByText("Only documents that finished processing can be re-indexed."))[0],
    ).toBeInTheDocument();
  });

  it("deletes only after confirmation; the row and the panel go away", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "old.md" });
    const { user, router } = renderApp(`/w/acme/knowledge/${doc.id}`, w);
    const panel = await screen.findByRole("dialog", { name: "old.md" });
    await user.click(within(panel).getByRole("button", { name: "Delete document…" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete old.md?" });
    expect(w.server.documents.get(doc.id)).toBeDefined();
    await user.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(w.server.documents.get(doc.id)).toBeDefined();

    await user.click(within(panel).getByRole("button", { name: "Delete document…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Delete old.md?" })).getByRole("button", {
        name: "Delete document",
      }),
    );
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/acme/knowledge"));
    expect(w.server.documents.get(doc.id)).toBeUndefined();
    expect(await screen.findByRole("heading", { name: "No documents yet" })).toBeInTheDocument();
    expect(screen.getAllByText("Deleted old.md.")[0]).toBeInTheDocument();
  });

  it("keeps the document when deletion fails, and treats 404 as already deleted", async () => {
    const w = await world();
    const doc = w.server.documents.seed(A, { filename: "keep.md" });
    const { user } = renderApp("/w/acme/knowledge", w);
    w.server.overrides[`DELETE /v1/documents/${doc.id}`] = () => problemResponse(500);
    let menu = await openRowMenu(user, "keep.md");
    await user.click(within(menu).getByRole("menuitem", { name: "Delete…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Delete keep.md?" })).getByRole("button", {
        name: "Delete document",
      }),
    );
    expect((await screen.findAllByText("Couldn't delete the document"))[0]).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "keep.md" })).toBeInTheDocument();

    w.server.overrides[`DELETE /v1/documents/${doc.id}`] = () =>
      problemResponse(404, { code: "document_not_found" });
    menu = await openRowMenu(user, "keep.md");
    await user.click(within(menu).getByRole("menuitem", { name: "Delete…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Delete keep.md?" })).getByRole("button", {
        name: "Delete document",
      }),
    );
    expect((await screen.findAllByText("keep.md was already deleted."))[0]).toBeInTheDocument();
  });

  it("gives viewers no write actions at all", async () => {
    const w = await world();
    w.server.role = "viewer";
    w.server.permissions = VIEWER;
    const doc = w.server.documents.seed(A, { filename: "policy.md", status: "failed" });
    const { user } = renderApp(`/w/acme/knowledge/${doc.id}`, w);
    const panel = await screen.findByRole("dialog", { name: "policy.md" });
    for (const name of [
      "Retry processing",
      "Re-index",
      "Delete document…",
      "Approve…",
      "Quarantine…",
    ]) {
      expect(within(panel).queryByRole("button", { name })).toBeNull();
    }
    await user.click(within(panel).getByRole("button", { name: "Close details" }));
    const menu = await openRowMenu(user, "policy.md");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent),
    ).toEqual(["View details", "Copy document ID"]);
  });

  it("runs the workspace re-index page by page and shows the API's totals", async () => {
    const w = await world();
    for (let i = 0; i < 5; i += 1) {
      const d = w.server.documents.seed(A, { filename: `d${i}.md` });
      if (i < 2) w.server.documents.indexState[d.id] = "missing";
    }
    w.server.documents.bulkPageSize = 2; // force three pages
    const { user } = renderApp("/w/acme/knowledge/review", w);
    await user.click(await screen.findByRole("button", { name: "Re-index workspace…" }));
    const dialog = await screen.findByRole("dialog", { name: "Re-index workspace" });
    await user.click(within(dialog).getByRole("button", { name: "Start re-index" }));
    expect(await within(dialog).findByText("Finished queuing.")).toBeInTheDocument();
    const totals = within(dialog).getByRole("status");
    expect(totals).toHaveTextContent("Considered5");
    expect(totals).toHaveTextContent("Queued for re-index2");
    expect(totals).toHaveTextContent("Already complete3");
    expect(w.server.calls.filter((c) => c === "POST /v1/documents/reindex")).toHaveLength(3);
  });
});

describe("Overview", () => {
  it("guides an empty workspace with the checklist and shows no numbers", async () => {
    const w = await world();
    renderApp("/w/acme", w);
    expect(await screen.findByRole("heading", { name: "Get started" })).toBeInTheDocument();
    expect(screen.getByText("Upload your first document")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Knowledge Base status" })).toBeNull();
    expect(screen.queryByRole("link", { name: /Ask a question/ })).toBeNull();
    expect(screen.getAllByRole("button", { name: /Upload documents/ }).length).toBeGreaterThan(0);
  });

  it("counts real documents, lists the newest, and shows audit activity to roles that may see it", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md", status: "ready", trust: "clean" });
    w.server.documents.seed(A, { filename: "b.md", status: "ready", trust: "flagged" });
    w.server.documents.seed(A, { filename: "c.md", status: "processing" });
    w.server.documents.seed(A, { filename: "d.md", status: "failed" });
    w.server.documents.seed(TENANTS.b.id, { filename: "foreign.md" });
    w.server.documents.audit.unshift({
      tenantId: A,
      id: "a1",
      created_at: new Date().toISOString(),
      actor_type: "user",
      actor_id: "99999999-0000-4000-8000-000000000009",
      session_id: null,
      action: "document.uploaded",
      resource_type: "document",
      resource_id: "x",
      outcome: "success",
      request_id: null,
      ip: null,
      user_agent: null,
      details: {},
    });
    renderApp("/w/acme", w);
    const tiles = await screen.findByRole("region", { name: "Knowledge Base status" });
    await waitFor(() =>
      expect(within(tiles).getByRole("link", { name: /Ready/ })).toHaveTextContent("2"),
    );
    expect(within(tiles).getByRole("link", { name: /Processing/ })).toHaveTextContent("1");
    expect(within(tiles).getByRole("link", { name: /Failed/ })).toHaveTextContent("1");
    expect(within(tiles).getByRole("link", { name: /Needs review/ })).toHaveTextContent("1");
    expect(screen.getByRole("link", { name: "d.md" })).toBeInTheDocument();
    expect(screen.queryByText("foreign.md")).toBeNull();
    expect(await screen.findByText("You uploaded a document")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Ask a question/ })).toHaveAttribute(
      "href",
      "/w/acme/ask",
    );
  });

  it("hides activity from roles without audit:read and never calls the audit API", async () => {
    const w = await world();
    w.server.role = "member";
    w.server.permissions = MEMBER;
    w.server.documents.seed(A, { filename: "a.md" });
    renderApp("/w/acme", w);
    await screen.findByRole("link", { name: "a.md" });
    expect(screen.queryByRole("heading", { name: "Recent activity" })).toBeNull();
    expect(w.server.calls).not.toContain("GET /v1/audit-log");
  });

  it("shows lower bounds, not guesses, when the workspace has more documents than were loaded", async () => {
    const w = await world();
    for (let i = 0; i < 501; i += 1) w.server.documents.seed(A, { filename: `d${i}.md` });
    renderApp("/w/acme", w);
    const tiles = await screen.findByRole("region", { name: "Knowledge Base status" });
    await waitFor(() =>
      expect(within(tiles).getByRole("link", { name: /Ready/ })).toHaveTextContent("≥ 500"),
    );
    expect(screen.getByText(/Counts cover the 500 newest documents/)).toBeInTheDocument();
  });

  it("shows an error with retry and no fabricated numbers when documents can't be loaded", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "a.md" });
    w.server.overrides["GET /v1/documents?limit=100"] = () => problemResponse(500);
    const { user } = renderApp("/w/acme", w);
    expect(await screen.findByText("Couldn't load this workspace's documents")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Knowledge Base status" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Get started" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("link", { name: "a.md" })).toBeInTheDocument();
  });
});

describe("workspace isolation", () => {
  it("after a switch in another tab, the old workspace's documents are gone from screen and cache", async () => {
    const w = await world();
    w.server.documents.seed(A, { filename: "acme-secret.md" });
    w.server.documents.seed(TENANTS.b.id, { filename: "beta-plan.md" });
    w.server.slowPaths = { "/v1/documents": 150 }; // an Acme response is still in flight at the switch
    const { router, runtime } = renderApp("/w/acme/knowledge", w);
    const tokens = new TokenStore();
    const other = new SessionCoordinator({
      fetch: w.server.fetch,
      tokens,
      mutex: webLocksMutex(w.hub.view("other")),
      channel: createSessionChannel(w.bus.open(), "other"),
      readCsrf: () => w.server.jar.csrf ?? null,
    });
    await other.bootstrap();
    await other.switchTenant(TENANTS.b.id);
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/beta"));
    await pause(400); // let the late Acme response arrive (it must be dropped)
    expect(screen.queryByText("acme-secret.md")).toBeNull();
    const queries = runtime.queryClient.getQueryCache().getAll();
    expect(JSON.stringify(queries.map((q) => q.state.data))).not.toContain("acme-secret.md");
    // No cache entry is keyed by the old workspace (its id still appears, legitimately, in the
    // user's list of memberships).
    expect(JSON.stringify(queries.map((q) => q.queryKey))).not.toContain(A);
    await router.navigate("/w/beta/knowledge");
    // Look inside the documents table: the Overview being left also links to this document.
    const table = await screen.findByRole("table", undefined, { timeout: 5000 });
    expect(within(table).getByRole("link", { name: "beta-plan.md" })).toBeInTheDocument();
    expect(screen.queryByText("acme-secret.md")).toBeNull();
    other.dispose();
  });
});
