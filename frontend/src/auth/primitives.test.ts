import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readCookie, readCsrfCookie } from "@/lib/cookies";
import { Bus } from "@/test/fakeBackend";
import { createSessionChannel, sessionMessageSchema } from "./channel";
import { refreshLeadMs } from "./coordinator";
import { readAccessClaims } from "./jwt";
import { localMutex } from "./mutex";
import { TabGuard } from "./tabGuard";
import { TokenStore } from "./tokenStore";

const enc = (v: unknown) =>
  btoa(JSON.stringify(v)).replace(/=+$/, "").replace(/\+/g, "-").replace(/\//g, "_");
const token = (sid: string, tid: string) =>
  `${enc({ alg: "EdDSA" })}.${enc({ sub: "u", tid, sid, exp: 1 })}.sig`;

describe("TokenStore", () => {
  it("bumps the epoch on a new session or clear, not on a same-session refresh", () => {
    const store = new TokenStore();
    const g1 = TokenStore.grantFrom(
      { access_token: token("s1", "t1"), csrf_token: "c", expires_in: 900 },
      0,
    )!;
    store.set(g1);
    expect(store.epoch).toBe(1);
    store.set({ ...g1, accessToken: "refreshed" });
    expect(store.epoch).toBe(1);
    store.set(
      TokenStore.grantFrom(
        { access_token: token("s2", "t2"), csrf_token: "c", expires_in: 900 },
        0,
      )!,
    );
    expect(store.epoch).toBe(2);
    store.clear();
    expect(store.epoch).toBe(3);
    expect(store.get()).toBeNull();
  });

  it("rejects tokens without routing claims", () => {
    expect(
      TokenStore.grantFrom({ access_token: "not-a-jwt", csrf_token: "c", expires_in: 1 }, 0),
    ).toBeNull();
    expect(readAccessClaims(token("s", "t"))).toMatchObject({ sid: "s", tid: "t", sub: "u" });
  });

  it("never touches browser storage", () => {
    const store = new TokenStore();
    store.set(
      TokenStore.grantFrom(
        { access_token: token("s1", "t1"), csrf_token: "c", expires_in: 900 },
        0,
      )!,
    );
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    expect(document.cookie).toBe("");
  });
});

describe("cookies", () => {
  it("reads the CSRF cookie under production and development names only", () => {
    expect(readCsrfCookie("a=1; __Host-nexus_csrf=prod%3Dx; nexus_csrf=dev")).toBe("prod=x");
    expect(readCsrfCookie("nexus_csrf=dev")).toBe("dev");
    expect(readCsrfCookie("nexus_refresh=should-never-be-visible")).toBeNull();
    expect(readCookie("x=1;y=2", "y")).toBe("2");
  });
});

describe("refresh timing", () => {
  it("refreshes 60 s early for normal tokens and a quarter early for short ones", () => {
    expect(refreshLeadMs(900)).toBe(60_000);
    expect(refreshLeadMs(60)).toBe(15_000);
  });
});

describe("session channel", () => {
  it("ignores malformed messages, unknown types and its own echoes", async () => {
    const bus = new Bus();
    const a = createSessionChannel(bus.open(), "a");
    const raw = bus.open();
    const b = createSessionChannel(bus.open(), "b");
    const received: string[] = [];
    b.subscribe((m) => received.push(m.type));
    a.subscribe((m) => received.push(`a:${m.type}`));
    raw.postMessage({ v: 1, type: "token", from: "x", access_token: "leak" });
    raw.postMessage({ v: 2, type: "logged-out", from: "x" });
    raw.postMessage("garbage");
    a.post({ type: "logged-out" });
    await new Promise((r) => setTimeout(r, 5));
    expect(received).toEqual(["logged-out"]);
  });

  it("has no message type that can carry a token", () => {
    const parsed = sessionMessageSchema.safeParse({
      v: 1,
      type: "refreshed",
      from: "x",
      access_token: "t",
    });
    expect(parsed.success && "access_token" in parsed.data).toBe(false);
  });
});

describe("session message validation", () => {
  const ok = (data: unknown) => sessionMessageSchema.safeParse(data).success;
  const tenantId = "0b0e7c1e-6a51-4c8e-9d0a-3f1c2b4d5e6f";

  it("accepts every known message shape", () => {
    for (const type of ["refreshed", "logged-out", "ended", "here", "takeover"]) {
      expect(ok({ v: 1, type, from: "tab" })).toBe(true);
    }
    expect(ok({ v: 1, type: "session-changed", from: "tab", tenantId })).toBe(true);
    expect(ok({ v: 1, type: "hello", from: "tab", startedAt: 12 })).toBe(true);
  });

  it("rejects wrong versions, senders, types and field values", () => {
    expect(ok(null)).toBe(false);
    expect(ok([])).toBe(false);
    expect(ok({ v: "1", type: "refreshed", from: "tab" })).toBe(false);
    expect(ok({ v: 1, type: "refreshed" })).toBe(false);
    expect(ok({ v: 1, type: "refreshed", from: "x".repeat(65) })).toBe(false);
    expect(ok({ v: 1, type: "session-changed", from: "tab" })).toBe(false);
    expect(ok({ v: 1, type: "session-changed", from: "tab", tenantId: "not-a-uuid" })).toBe(false);
    expect(ok({ v: 1, type: "hello", from: "tab", startedAt: "now" })).toBe(false);
    expect(ok({ v: 1, type: "hello", from: "tab", startedAt: Number.NaN })).toBe(false);
    expect(ok({ v: 1, type: "constructor", from: "tab" })).toBe(false);
  });

  it("drops every field it does not know", () => {
    const parsed = sessionMessageSchema.safeParse({
      v: 1,
      type: "session-changed",
      from: "tab",
      tenantId,
      refresh_token: "leak",
    });
    expect(parsed.success && Object.keys(parsed.data).sort()).toEqual([
      "from",
      "tenantId",
      "type",
      "v",
    ]);
  });
});

describe("single-tab guard (no Web Locks)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  });
  afterEach(() => vi.useRealTimers());

  it("lets the first tab run, blocks the second, and supports takeover", async () => {
    const bus = new Bus();
    const g1 = new TabGuard(createSessionChannel(bus.open(), "t1"), "t1", 1);
    const s1 = g1.start(300);
    await vi.advanceTimersByTimeAsync(400);
    expect(await s1).toBe("active");

    const g2 = new TabGuard(createSessionChannel(bus.open(), "t2"), "t2", 2);
    const s2 = g2.start(300);
    await vi.advanceTimersByTimeAsync(400);
    expect(await s2).toBe("blocked");

    g2.takeOver();
    await vi.advanceTimersByTimeAsync(10);
    expect(g2.state).toBe("active");
    expect(g1.state).toBe("blocked");
  });

  it("breaks a simultaneous start by age: exactly one tab is active", async () => {
    const bus = new Bus();
    const g1 = new TabGuard(createSessionChannel(bus.open(), "t1"), "t1", 5);
    const g2 = new TabGuard(createSessionChannel(bus.open(), "t2"), "t2", 5);
    const both = Promise.all([g1.start(300), g2.start(300)]);
    await vi.advanceTimersByTimeAsync(400);
    const states = await both;
    expect(states.sort()).toEqual(["active", "blocked"]);
  });

  it("the in-tab mutex serializes tasks and survives failures", async () => {
    vi.useRealTimers();
    const mutex = localMutex();
    const order: number[] = [];
    let running = 0;
    let maxRunning = 0;
    const task = (n: number, fail = false) =>
      mutex.run(async () => {
        running += 1;
        maxRunning = Math.max(maxRunning, running);
        await new Promise((r) => setTimeout(r, 2));
        order.push(n);
        running -= 1;
        if (fail) throw new Error("x");
        return n;
      });
    const results = await Promise.allSettled([task(1), task(2, true), task(3)]);
    expect(order).toEqual([1, 2, 3]);
    expect(maxRunning).toBe(1);
    expect(results.map((r) => r.status)).toEqual(["fulfilled", "rejected", "fulfilled"]);
  });
});
