import { describe, expect, it, vi } from "vitest";
import { TokenStore } from "@/auth/tokenStore";
import { ApiClient, buildUrl } from "./client";

function jwt(sid: string, tid = "t-1") {
  const enc = (v: unknown) => btoa(JSON.stringify(v)).replace(/=+$/, "");
  return `${enc({ alg: "EdDSA" })}.${enc({ sub: "u-1", tid, sid, exp: 0 })}.sig`;
}

function grant(sid = "s-1", tid = "t-1") {
  return TokenStore.grantFrom(
    { access_token: jwt(sid, tid), csrf_token: "c", expires_in: 900 },
    Date.now(),
  )!;
}

function json(status: number, body: unknown = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function setup(responses: Array<Response | (() => Response | Promise<Response>)>) {
  const tokens = new TokenStore();
  tokens.set(grant());
  const fetch = vi.fn(async () => {
    const next = responses.shift();
    if (!next) throw new Error("unexpected request");
    return typeof next === "function" ? next() : next;
  });
  const refresh = vi.fn(async () => tokens.set({ ...grant(), accessToken: jwt("s-1") + "2" }));
  const onUnauthorized = vi.fn();
  const api = new ApiClient({
    fetch: fetch as unknown as typeof globalThis.fetch,
    tokens,
    refresh,
    onUnauthorized,
  });
  return { api, fetch, refresh, onUnauthorized, tokens };
}

describe("ApiClient", () => {
  it("sends same-origin requests with the bearer token and JSON bodies, never an API key", async () => {
    const { api, fetch, tokens } = setup([json(200, { ok: true })]);
    await expect(
      api.post("/v1/x", { a: 1 }, { query: { limit: 5, cursor: undefined } }),
    ).resolves.toEqual({ ok: true });
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/v1/x?limit=5");
    expect(init.credentials).toBe("same-origin");
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe(`Bearer ${tokens.get()!.accessToken}`);
    expect(headers["X-API-Key"]).toBeUndefined();
    expect(init.body).toBe('{"a":1}');
  });

  it("sends only allowlisted extra headers and never lets them replace its own", async () => {
    const { api, fetch, tokens } = setup([json(202, {})]);
    await api.post(
      "/v1/agents/a/runs",
      { input: "x" },
      {
        headers: {
          "Idempotency-Key": "k-1",
          Authorization: "Bearer stolen",
          "X-API-Key": "nx_secret",
          "Content-Type": "text/plain",
        },
      },
    );
    const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    const headers = init.headers as Record<string, string>;
    expect(headers["Idempotency-Key"]).toBe("k-1");
    expect(headers.Authorization).toBe(`Bearer ${tokens.get()!.accessToken}`);
    expect(headers["X-API-Key"]).toBeUndefined();
    expect(headers["Content-Type"]).toBe("application/json");
  });

  it("refuses absolute URLs (no cross-origin requests)", () => {
    expect(() => buildUrl("https://evil.example/v1/me")).toThrow();
  });

  it("on 401 refreshes once and retries once with the new token", async () => {
    const { api, fetch, refresh } = setup([json(401), json(200, { ok: 1 })]);
    await expect(api.get("/v1/me")).resolves.toEqual({ ok: 1 });
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(fetch).toHaveBeenCalledTimes(2);
    const retried = (fetch.mock.calls[1] as unknown as [string, RequestInit])[1].headers as Record<
      string,
      string
    >;
    expect(retried.Authorization).toMatch(/2$/);
  });

  it("ends the session when the refreshed token is still rejected (no loop)", async () => {
    const { api, refresh, onUnauthorized } = setup([json(401), json(401)]);
    await expect(api.get("/v1/me")).rejects.toMatchObject({ kind: "session-ended" });
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("skips the refresh when another caller already refreshed during the request", async () => {
    const { api, refresh, tokens } = setup([
      () => {
        tokens.set({ ...grant(), accessToken: "already-new" });
        return json(401);
      },
      json(200, { ok: 1 }),
    ]);
    await expect(api.get("/v1/me")).resolves.toEqual({ ok: 1 });
    expect(refresh).not.toHaveBeenCalled();
  });

  it("drops a response that arrives after the session changed (stale)", async () => {
    const { api, tokens } = setup([
      () => {
        tokens.set(grant("s-2", "t-2")); // switch happened while in flight
        return json(200, { secret: "workspace A data" });
      },
    ]);
    await expect(api.get("/v1/documents")).rejects.toMatchObject({ kind: "stale" });
  });

  it("does not replay a request when the refresh lands in a different session", async () => {
    const { api, fetch, tokens } = setup([json(401)]);
    const client = new ApiClient({
      fetch: fetch as unknown as typeof globalThis.fetch,
      tokens,
      refresh: async () => tokens.set(grant("s-9", "t-9")),
      onUnauthorized: () => {},
    });
    await expect(client.get("/v1/documents")).rejects.toMatchObject({ kind: "stale" });
    expect(fetch).toHaveBeenCalledTimes(1);
    void api;
  });

  it("normalizes network failures and caller cancellation", async () => {
    const { api } = setup([
      () => {
        throw new TypeError("Failed to fetch");
      },
    ]);
    await expect(api.get("/v1/me")).rejects.toMatchObject({ kind: "network" });
    const controller = new AbortController();
    const aborting = setup([
      () => {
        controller.abort();
        throw new DOMException("Aborted", "AbortError");
      },
    ]);
    await expect(aborting.api.get("/v1/me", { signal: controller.signal })).rejects.toMatchObject({
      kind: "aborted",
    });
  });

  it("does not retry a failed POST (mutations are never replayed)", async () => {
    const { api, fetch } = setup([json(503, { title: "Unavailable" })]);
    await expect(api.post("/v1/rag/query", { question: "q" })).rejects.toMatchObject({
      status: 503,
    });
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("returns undefined for 204", async () => {
    const { api } = setup([new Response(null, { status: 204 })]);
    await expect(api.delete("/v1/x")).resolves.toBeUndefined();
  });
});
