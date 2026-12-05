/**
 * Unit tests for the Knowledge Base building blocks: client-side file checks, the polling rules,
 * the upload helper (session rules, error mapping) and the upload queue.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiClient } from "@/api/client";
import { ApiError } from "@/api/errors";
import type { DocumentOut } from "@/api/types";
import {
  DocumentUploader,
  xhrTransport,
  type TransportRequest,
  type TransportResponse,
} from "@/api/upload";
import { TokenStore } from "@/auth/tokenStore";
import { checkFile, formatBytes, MAX_DOCUMENT_BYTES } from "@/lib/documentFiles";
import { relativeTime, shorten } from "@/lib/format";
import { FakeBackend, TENANTS } from "@/test/fakeBackend";
import { createPoller, isActive, pollInterval } from "./polling";
import { allowedDecisions, canReindex, canRetryIngestion } from "./queries";
import { ingestionErrorText } from "./status";
import { UploadManager, type UploadItem } from "./uploadManager";

const NOW = Date.parse("2026-11-26T12:00:00Z");

function doc(
  status: DocumentOut["ingestion"] extends infer I
    ? I extends { status: infer S }
      ? S
      : never
    : never,
  ageMs = 0,
  trust?: string,
): DocumentOut {
  const at = new Date(NOW - ageMs).toISOString();
  return {
    id: "d0000000-0000-4000-8000-000000000001",
    filename: "a.md",
    content_type: "text/markdown",
    size_bytes: 10,
    content_sha256: "x",
    created_by_type: "user",
    created_by: "u",
    created_at: at,
    ingestion: { status, attempts: 1, chunk_count: null, error_code: null, updated_at: at },
    trust: trust
      ? ({
          level: trust,
          screening_version: "v",
          screened_by: "ingestion",
          instruction_findings: 0,
          flagged_chunks: 0,
          superseded: false,
          screened_at: at,
          reviewed_at: null,
        } as DocumentOut["trust"])
      : null,
  };
}

describe("file checks mirror the backend", () => {
  it.each([
    ["notes.txt", "text/plain"],
    ["Plan 2026.md", "text/markdown"],
    ["README.MARKDOWN", "text/markdown"],
    ["über-café.md", "text/markdown"],
  ])("accepts %s as %s", (name, type) => {
    expect(checkFile({ name, size: 10 })).toMatchObject({ ok: true, contentType: type });
  });

  it.each([
    ["scan.pdf", "unsupported_type"],
    ["noextension", "unsupported_type"],
    [".hidden.md", "invalid_name"],
    ["a/b.md", "invalid_name"],
    ["what?.md", "invalid_name"],
    ["trailing.md ", "unsupported_type"],
    [" leading.md", "invalid_name"],
    ["zero​width.md", "invalid_name"],
    ["nbsp name.md", "invalid_name"],
    ["tab\tname.md", "invalid_name"],
    [`${"a".repeat(253)}.md`, "invalid_name"],
  ])("rejects %j (%s)", (name, reason) => {
    expect(checkFile({ name, size: 10 })).toMatchObject({ ok: false, reason });
  });

  it("enforces 1 byte to 10 MiB", () => {
    expect(checkFile({ name: "a.md", size: 0 })).toMatchObject({ ok: false, reason: "empty" });
    expect(checkFile({ name: "a.md", size: MAX_DOCUMENT_BYTES })).toMatchObject({ ok: true });
    expect(checkFile({ name: "a.md", size: MAX_DOCUMENT_BYTES + 1 })).toMatchObject({
      ok: false,
      reason: "too_large",
    });
  });

  it("formats sizes and times", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(4300)).toBe("4.2 KB");
    expect(formatBytes(5 * 1024 * 1024)).toBe("5.0 MB");
    expect(relativeTime(new Date(NOW - 10_000).toISOString(), NOW)).toBe("just now");
    expect(relativeTime(new Date(NOW - 5 * 60_000).toISOString(), NOW)).toMatch(/5 min/);
    expect(shorten("0123456789abcdefXYZ")).toBe("01234567…fXYZ");
  });
});

describe("polling rules", () => {
  it("polls only while something is pending or processing", () => {
    expect(pollInterval([doc("ready"), doc("failed"), doc("cancelled")], null, NOW)).toBe(false);
    expect(pollInterval([], null, NOW)).toBe(false);
    expect(pollInterval([doc("ready"), doc("pending")], null, NOW)).toBe(2000);
    expect(pollInterval([doc("processing")], null, NOW)).toBe(2000);
  });

  it("slows down: 2 s for 30 s, 5 s to five minutes, then 15 s", () => {
    const docs = [doc("processing")];
    expect(pollInterval(docs, NOW - 10_000, NOW)).toBe(2000);
    expect(pollInterval(docs, NOW - 31_000, NOW)).toBe(5000);
    expect(pollInterval(docs, NOW - 6 * 60_000, NOW)).toBe(15_000);
  });

  it("stops polling a processing attempt the backend treats as abandoned (15 min)", () => {
    const stale = doc("processing", 16 * 60_000);
    expect(isActive(stale, NOW)).toBe(false);
    expect(pollInterval([stale], null, NOW)).toBe(false);
    expect(canRetryIngestion(stale, NOW)).toBe(true);
  });

  it("the poller restarts its fast window after a quiet period", () => {
    let now = NOW;
    const poller = createPoller(() => now);
    expect(poller([doc("pending")])).toBe(2000);
    now += 40_000;
    expect(
      poller([
        {
          ...doc("pending"),
          ingestion: { ...doc("pending").ingestion!, updated_at: new Date(now).toISOString() },
        },
      ]),
    ).toBe(5000);
    expect(poller([doc("ready")])).toBe(false);
    expect(poller(undefined)).toBe(false);
    now += 1000;
    expect(
      poller([
        {
          ...doc("pending"),
          ingestion: { ...doc("pending").ingestion!, updated_at: new Date(now).toISOString() },
        },
      ]),
    ).toBe(2000);
  });
});

describe("eligibility follows the backend state machines", () => {
  it("trust decisions", () => {
    expect(allowedDecisions(doc("ready", 0, "clean"))).toEqual(["quarantine"]);
    expect(allowedDecisions(doc("ready", 0, "flagged"))).toEqual(["approve", "quarantine"]);
    expect(allowedDecisions(doc("ready", 0, "approved"))).toEqual(["quarantine"]);
    expect(allowedDecisions(doc("ready", 0, "quarantined"))).toEqual(["approve"]);
    expect(allowedDecisions(doc("ready"))).toEqual([]); // unscreened: 409 document_not_screened
  });

  it("re-index only when ready; retry for failed, stale processing, long-pending", () => {
    expect(canReindex(doc("ready"))).toBe(true);
    for (const s of ["pending", "processing", "failed", "cancelled"] as const)
      expect(canReindex(doc(s))).toBe(false);
    expect(canRetryIngestion(doc("failed"), NOW)).toBe(true);
    expect(canRetryIngestion(doc("processing", 60_000), NOW)).toBe(false);
    expect(canRetryIngestion(doc("pending", 10_000), NOW)).toBe(false);
    expect(canRetryIngestion(doc("pending", 3 * 60_000), NOW)).toBe(true);
    expect(canRetryIngestion(doc("ready"), NOW)).toBe(false);
    expect(canRetryIngestion(doc("cancelled"), NOW)).toBe(false);
  });

  it("explains ingestion error codes, including unknown ones", () => {
    expect(ingestionErrorText("too_many_chunks")).toMatch(/too large to index/);
    expect(ingestionErrorText("vector_store_unavailable")).toMatch(/Retry processing/);
    expect(ingestionErrorText("brand_new_code")).toContain("(brand_new_code)");
  });
});

// ------------------------------------------------------------------------------ uploader

function jwt(sid: string) {
  const enc = (v: unknown) => btoa(JSON.stringify(v)).replace(/=+$/, "");
  return `${enc({ alg: "EdDSA" })}.${enc({ sub: "u-1", tid: "t-1", sid, exp: 0 })}.sig`;
}
const grant = (sid = "s-1") =>
  TokenStore.grantFrom({ access_token: jwt(sid), csrf_token: "c", expires_in: 900 }, 0)!;
const ok = (status: number, body: unknown = {}): TransportResponse => ({
  status,
  body: JSON.stringify(body),
  header: () => null,
});
const file = (name = "a.md", size = 100) => new File(["x".repeat(size)], name, { lastModified: 1 });

describe("DocumentUploader", () => {
  function setup(responses: Array<TransportResponse | (() => TransportResponse)>) {
    const tokens = new TokenStore();
    tokens.set(grant());
    const sent: TransportRequest[] = [];
    const refresh = vi.fn(async () => tokens.set({ ...grant(), accessToken: `${jwt("s-1")}2` }));
    const onUnauthorized = vi.fn();
    const uploader = new DocumentUploader({
      tokens,
      refresh,
      onUnauthorized,
      transport: async (request) => {
        sent.push(request);
        const next = responses.shift();
        if (!next) throw new Error("unexpected upload");
        return typeof next === "function" ? next() : next;
      },
    });
    return { uploader, tokens, sent, refresh, onUnauthorized };
  }
  const input = { file: file(), filename: "plan 2026.md", contentType: "text/markdown" as const };

  it("posts the raw file with the filename in the query and the right content type", async () => {
    const { uploader, sent, tokens } = setup([ok(201, { id: "d1" })]);
    await expect(uploader.upload(input)).resolves.toEqual({ id: "d1" });
    expect(sent[0]!.url).toBe("/v1/documents?filename=plan%202026.md");
    expect(sent[0]!.headers).toMatchObject({
      "Content-Type": "text/markdown",
      Authorization: `Bearer ${tokens.get()!.accessToken}`,
    });
    expect(sent[0]!.body).toBe(input.file);
  });

  it("refreshes once on 401 and sends the file again", async () => {
    const { uploader, sent, refresh } = setup([ok(401), ok(201, { id: "d1" })]);
    await uploader.upload(input);
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(sent).toHaveLength(2);
  });

  it("ends the session on a second 401 and maps error codes", async () => {
    const a = setup([ok(401), ok(401)]);
    await expect(a.uploader.upload(input)).rejects.toMatchObject({ kind: "session-ended" });
    expect(a.onUnauthorized).toHaveBeenCalled();
    const b = setup([ok(413, { status: 413, code: "document_too_large" })]);
    await expect(b.uploader.upload(input)).rejects.toMatchObject({
      status: 413,
      code: "document_too_large",
    });
  });

  it("drops a response that arrives after the workspace changed", async () => {
    const { uploader, tokens } = setup([
      () => {
        tokens.set(grant("s-2"));
        return ok(201, { id: "d1" });
      },
    ]);
    await expect(uploader.upload(input)).rejects.toMatchObject({ kind: "stale" });
  });
});

describe("xhrTransport", () => {
  class FakeXhr {
    static last: FakeXhr;
    upload = { onprogress: null as null | ((e: unknown) => void) };
    onload: null | (() => void) = null;
    onerror: null | (() => void) = null;
    onabort: null | (() => void) = null;
    ontimeout: null | (() => void) = null;
    status = 0;
    responseText = "";
    withCredentials = true;
    headers: Record<string, string> = {};
    opened: string[] = [];
    body: unknown;
    constructor() {
      FakeXhr.last = this;
    }
    open(method: string, url: string) {
      this.opened = [method, url];
    }
    setRequestHeader(name: string, value: string) {
      this.headers[name] = value;
    }
    getResponseHeader(name: string) {
      return name === "x-request-id" ? "req-9" : null;
    }
    send(body: unknown) {
      this.body = body;
    }
    abort() {
      this.onabort?.();
    }
  }
  beforeEach(() => vi.stubGlobal("XMLHttpRequest", FakeXhr));
  afterEach(() => vi.unstubAllGlobals());

  it("reports transfer progress and resolves with the response", async () => {
    const progress: number[] = [];
    const promise = xhrTransport({
      url: "/v1/documents?filename=a.md",
      headers: { Authorization: "Bearer t" },
      body: file(),
      onProgress: (sent, total) => progress.push(sent / total),
    });
    const xhr = FakeXhr.last;
    expect(xhr.opened).toEqual(["POST", "/v1/documents?filename=a.md"]);
    xhr.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 });
    xhr.upload.onprogress?.({ lengthComputable: true, loaded: 100, total: 100 });
    xhr.status = 201;
    xhr.responseText = "{}";
    xhr.onload?.();
    const result = await promise;
    expect(progress).toEqual([0.5, 1]);
    expect(result.status).toBe(201);
    expect(result.header("x-request-id")).toBe("req-9");
  });

  it("maps network failures and cancellation", async () => {
    const failing = xhrTransport({ url: "/x", headers: {}, body: file() });
    FakeXhr.last.onerror?.();
    await expect(failing).rejects.toMatchObject({ kind: "network" });
    const controller = new AbortController();
    const cancelled = xhrTransport({
      url: "/x",
      headers: {},
      body: file(),
      signal: controller.signal,
    });
    controller.abort();
    await expect(cancelled).rejects.toMatchObject({ kind: "aborted" });
  });
});

// ------------------------------------------------------------------------------ queue

describe("UploadManager", () => {
  let server: FakeBackend;
  let manager: UploadManager;
  let tokens: TokenStore;
  let uploaded: DocumentOut[];

  const settled = async (predicate: (items: readonly UploadItem[]) => boolean) => {
    for (let i = 0; i < 400; i += 1) {
      if (predicate(manager.getSnapshot())) return manager.getSnapshot();
      await new Promise((r) => setTimeout(r, 5));
    }
    throw new Error(`not settled: ${JSON.stringify(manager.getSnapshot())}`);
  };
  const done = (items: readonly UploadItem[]) =>
    items.length > 0 && items.every((i) => !["queued", "uploading", "checking"].includes(i.state));

  beforeEach(async () => {
    server = new FakeBackend();
    server.latencyMs = 2;
    const res = await server.fetch("/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ email: "u", password: "correct horse battery" }),
    });
    tokens = new TokenStore();
    tokens.set(TokenStore.grantFrom(await res.json(), Date.now())!);
    const deps = { tokens, refresh: async () => {}, onUnauthorized: () => {} };
    uploaded = [];
    manager = new UploadManager({
      uploader: new DocumentUploader({ ...deps, transport: server.uploadTransport }),
      api: new ApiClient({ ...deps, fetch: server.fetch }),
      onUploaded: (d) => uploaded.push(d),
      hash: async (f) => server.documents.hashOf((f as File).name, f.size),
    });
  });

  // A test may end with a transfer still in flight (the duplicate-file test does). Without this
  // its late onUploaded lands in a later test's `uploaded` array, because the callback closes over
  // the variable that beforeEach reassigns. Aborting is what the product does on unmount.
  afterEach(() => manager.abortAll());

  it("rejects invalid files without sending them and uploads the valid ones", async () => {
    manager.add([file("ok.md"), file("scan.pdf"), file("empty.txt", 0)]);
    const items = await settled(done);
    expect(items.map((i) => [i.name, i.state])).toEqual([
      ["ok.md", "uploaded"],
      ["scan.pdf", "rejected"],
      ["empty.txt", "rejected"],
    ]);
    expect(items[1]!.message).toMatch(/Unsupported type \(\.pdf\)/);
    expect(server.documents.uploads.map((u) => u.filename)).toEqual(["ok.md"]);
    expect(uploaded).toHaveLength(1);
    // Uploaded means stored and queued: processing has not happened.
    expect(items[0]!.document?.ingestion?.status).toBe("pending");
  });

  it("runs at most two transfers at once and reports transfer progress", async () => {
    server.latencyMs = 15;
    let peak = 0;
    manager.subscribe(() => {
      peak = Math.max(peak, manager.getSnapshot().filter((i) => i.state === "uploading").length);
    });
    const progress = new Set<number>();
    manager.subscribe(() => manager.getSnapshot().forEach((i) => progress.add(i.progress)));
    manager.add([file("1.md"), file("2.md"), file("3.md"), file("4.md"), file("5.md")]);
    await settled(done);
    expect(peak).toBe(2);
    expect(progress.has(0.5)).toBe(true);
    expect(server.documents.uploads).toHaveLength(5);
  });

  it("ignores a file that is already queued or in transfer (no double submission)", async () => {
    server.latencyMs = 15;
    const f = file("same.md");
    manager.add([f]);
    manager.add([f, f]);
    expect(manager.getSnapshot()).toHaveLength(1);
    await settled(done);
    expect(server.documents.uploads).toHaveLength(1);
    manager.add([f]); // allowed again once the first finished (the user chose to re-upload)
    expect(manager.getSnapshot()).toHaveLength(2);
  });

  it("maps backend failures and offers retry only where it can help", async () => {
    server.documents.uploadScript = [413, 415, 422, 503];
    manager.add([file("a.md"), file("b.md"), file("c.md"), file("d.md")]);
    const items = await settled(done);
    expect(items.map((i) => [i.state, i.message, i.retryable])).toEqual([
      ["failed", "Too large (max 10 MB).", false],
      ["failed", "Unsupported type.", false],
      ["failed", "Not readable text (UTF-8 required).", false],
      ["failed", "Storage unavailable. Retry shortly.", true],
    ]);
    manager.retry(items[3]!.id);
    const after = await settled(done);
    expect(after[3]!.state).toBe("uploaded");
  });

  it("cancels a transfer in flight and a queued one", async () => {
    server.documents.uploadScript = ["hang", "hang"];
    manager.add([file("1.md"), file("2.md"), file("3.md")]);
    await settled((items) => items.filter((i) => i.state === "uploading").length === 2);
    const [first, , third] = manager.getSnapshot();
    manager.cancel(third!.id); // still queued
    manager.cancel(first!.id); // in flight
    const items = await settled(
      (list) => list[0]!.state === "cancelled" && list[2]!.state === "cancelled",
    );
    expect(items[1]!.state).toBe("uploading");
    expect(server.documents.uploads).toHaveLength(0);
    manager.abortAll();
    expect(manager.getSnapshot()).toEqual([]);
  });

  it("after a lost connection, retry finds the stored document instead of uploading twice", async () => {
    server.documents.uploadScript = ["stored-then-lost"];
    manager.add([file("report.md")]);
    const failed = await settled(done);
    expect(failed[0]).toMatchObject({
      state: "failed",
      retryable: true,
      message: "Connection lost. Retry to continue.",
    });
    manager.retry(failed[0]!.id);
    const items = await settled(done);
    expect(items[0]!.state).toBe("uploaded");
    expect(server.documents.uploads).toHaveLength(1); // not sent a second time
    expect(uploaded).toHaveLength(1);
  });

  it("after a lost connection where nothing was stored, retry uploads once", async () => {
    server.documents.uploadScript = ["network"];
    manager.add([file("report.md")]);
    const failed = await settled(done);
    manager.retry(failed[0]!.id);
    const items = await settled(done);
    expect(items[0]!.state).toBe("uploaded");
    expect(server.documents.uploads).toHaveLength(1);
  });

  it("marks transfers cancelled when the workspace changes mid-upload", async () => {
    server.latencyMs = 20;
    manager.add([file("a.md")]);
    await settled((items) => items[0]!.state === "uploading");
    const other = await server.fetch("/v1/auth/switch-tenant", {
      method: "POST",
      headers: { Authorization: `Bearer ${tokens.get()!.accessToken}` },
      body: JSON.stringify({ tenant_id: TENANTS.b.id }),
    });
    tokens.set(TokenStore.grantFrom(await other.json(), Date.now())!);
    const items = await settled(done);
    expect(items[0]).toMatchObject({ state: "cancelled", message: "The workspace changed." });
    expect(uploaded).toHaveLength(0);
  });

  it("is an ApiError-safe queue: unknown failures are retryable and never crash the pump", async () => {
    const broken = new UploadManager({
      uploader: {
        upload: async () => Promise.reject(new ApiError({ kind: "http", status: 500 })),
      } as never,
      api: {} as never,
      onUploaded: () => {},
    });
    broken.add([file("x.md"), file("y.md"), file("z.md")]);
    for (let i = 0; i < 100 && broken.activeCount > 0; i += 1)
      await new Promise((r) => setTimeout(r, 2));
    expect(broken.getSnapshot().map((i) => i.state)).toEqual(["failed", "failed", "failed"]);
    expect(broken.getSnapshot()[0]!.retryable).toBe(true);
  });
});
