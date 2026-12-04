/**
 * Cross-tab session protocol, against a fake backend that enforces refresh rotation and reuse
 * detection exactly like the real one. Each "tab" has its own token store, coordinator and API
 * client; tabs share one cookie jar, one Web Locks hub and one BroadcastChannel bus.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiClient } from "@/api/client";
import { type ApiError } from "@/api/errors";
import { Bus, FakeBackend, LockHub, TENANTS } from "@/test/fakeBackend";
import { createSessionChannel } from "./channel";
import {
  MAX_REFRESHES_PER_MINUTE,
  ORPHANED_RENEWAL_WAIT_MS,
  SessionCoordinator,
  type CoordinatorEvent,
} from "./coordinator";
import type { RenewalMarker } from "./renewalMarker";
import { localMutex, LockTimeoutError, webLocksMutex, type SessionMutex } from "./mutex";
import { TokenStore } from "./tokenStore";

interface Tab {
  id: string;
  tokens: TokenStore;
  coordinator: SessionCoordinator;
  api: ApiClient;
  events: CoordinatorEvent[];
}

let server: FakeBackend;
let hub: LockHub;
let bus: Bus;
let tabs: Tab[];

function openTab(id: string, mutex?: SessionMutex): Tab {
  const tokens = new TokenStore();
  const channel = createSessionChannel(bus.open(), id);
  const coordinator = new SessionCoordinator({
    fetch: server.fetch,
    tokens,
    mutex: mutex ?? webLocksMutex(hub.view(id)),
    channel,
    readCsrf: () => server.jar.csrf ?? null,
    now: () => Date.now(),
  });
  const api = new ApiClient({
    fetch: server.fetch,
    tokens,
    refresh: () => coordinator.refresh(),
    onUnauthorized: () => coordinator.expire(),
  });
  const events: CoordinatorEvent[] = [];
  coordinator.subscribe((e) => events.push(e));
  const tab = { id, tokens, coordinator, api, events };
  tabs.push(tab);
  return tab;
}

const settle = (ms = 50) => vi.advanceTimersByTimeAsync(ms);

async function signIn(tab: Tab) {
  const p = tab.coordinator.login({
    email: "user@example.test",
    password: "correct horse battery",
  });
  await settle();
  await p;
}

/** Every string the protocol must never broadcast. */
function secretsSeen(): string[] {
  const secrets = new Set<string>();
  for (const s of server.refreshTokens.keys()) secrets.add(s);
  for (const tab of tabs) {
    const g = tab.tokens.get();
    if (g) {
      secrets.add(g.accessToken);
      secrets.add(g.csrfToken);
    }
  }
  return [...secrets];
}

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"],
  });
  server = new FakeBackend();
  hub = new LockHub();
  bus = new Bus();
  tabs = [];
});

afterEach(() => {
  for (const tab of tabs) tab.coordinator.dispose();
  vi.useRealTimers();
});

describe("single tab", () => {
  it("bootstraps from the refresh cookie, and reports no session without one", async () => {
    const t1 = openTab("t1");
    await expect(t1.coordinator.bootstrap()).resolves.toBe(false);
    expect(server.stats.refreshCalls).toBe(0); // no cookie, no network call

    await signIn(t1);
    const t2 = openTab("t2"); // a page load in a new tab
    const boot = t2.coordinator.bootstrap();
    await settle();
    await expect(boot).resolves.toBe(true);
    expect(t2.tokens.get()?.tenantId).toBe(TENANTS.a.id);
  });

  it("sends every cookie-rotating request so that it outlives the page (keepalive)", async () => {
    // A page left while its renewal is in flight must still receive the rotated cookie;
    // otherwise the next page presents the old token and the session is revoked as reuse.
    const seen: Array<{ path: string; keepalive: boolean | undefined }> = [];
    const record: typeof fetch = (input, init) => {
      seen.push({ path: String(input), keepalive: init?.keepalive });
      return server.fetch(input, init);
    };
    const tokens = new TokenStore();
    const coordinator = new SessionCoordinator({
      fetch: record,
      tokens,
      mutex: webLocksMutex(hub.view("keepalive")),
      channel: createSessionChannel(bus.open(), "keepalive"),
      readCsrf: () => server.jar.csrf ?? null,
      now: () => Date.now(),
    });
    const run = async (call: Promise<unknown>) => {
      await settle(); // the fake backend answers on (fake) timers
      await call;
    };
    await run(coordinator.login({ email: "user@example.test", password: "correct horse battery" }));
    await run(coordinator.refresh());
    await run(coordinator.logout());
    coordinator.dispose();
    expect(seen.map((s) => s.path)).toEqual([
      "/v1/auth/login",
      "/v1/auth/refresh",
      "/v1/auth/logout",
    ]);
    expect(seen.every((s) => s.keepalive === true)).toBe(true);
  });

  it("shares one refresh between concurrent callers (simultaneous 401s)", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    // Invalidate the access token signature: every API call now gets 401.
    const g = t1.tokens.get()!;
    t1.tokens.set({ ...g, accessToken: g.accessToken.replace(/\.valid$/, ".bad") });
    const before = server.stats.refreshCalls;
    const calls = Array.from({ length: 8 }, () => t1.api.get<{ tenantId: string }>("/v1/echo"));
    await settle(200);
    const results = await Promise.all(calls);
    expect(results.every((r) => r.tenantId === TENANTS.a.id)).toBe(true);
    expect(server.stats.refreshCalls - before).toBe(1);
    expect(server.stats.reuseDetected).toBe(0);
  });

  it("ends the session when the refresh is refused, without retrying it", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    server.revokeAll();
    const g = t1.tokens.get()!;
    t1.tokens.set({ ...g, accessToken: g.accessToken.replace(/\.valid$/, ".bad") });
    const call = t1.api.get("/v1/echo");
    const assertion = expect(call).rejects.toMatchObject({ kind: "session-ended" });
    await settle(200);
    await assertion;
    expect(t1.tokens.get()).toBeNull();
    expect(t1.events).toContainEqual({ type: "ended", reason: "expired", remote: false });
    expect(server.stats.refreshCalls).toBe(1);
  });

  it("refuses to loop: at most MAX_REFRESHES_PER_MINUTE network refreshes", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    const outcomes: string[] = [];
    for (let i = 0; i < MAX_REFRESHES_PER_MINUTE + 3; i += 1) {
      const p = t1.coordinator.refresh().then(
        () => "ok",
        (e: ApiError) => e.title,
      );
      await settle();
      outcomes.push(await p);
    }
    expect(outcomes.filter((o) => o === "ok")).toHaveLength(MAX_REFRESHES_PER_MINUTE);
    expect(outcomes.at(-1)).toBe("Too many session renewals");
    expect(t1.tokens.get()).not.toBeNull(); // throttling is transient, not a sign-out
  });
});

describe("a renewal left behind by a page that is gone", () => {
  function fakeMarker(initial: number | null) {
    let value = initial;
    const log: string[] = [];
    const marker: RenewalMarker = {
      read: () => value,
      set: (at) => {
        value = at;
        log.push("set");
      },
      clear: () => {
        value = null;
        log.push("clear");
      },
    };
    return {
      marker,
      log,
      get value() {
        return value;
      },
    };
  }

  function coordinatorWith(marker: RenewalMarker, id: string) {
    const coordinator = new SessionCoordinator({
      fetch: server.fetch,
      tokens: new TokenStore(),
      mutex: webLocksMutex(hub.view(id)),
      channel: createSessionChannel(bus.open(), id),
      readCsrf: () => server.jar.csrf ?? null,
      now: () => Date.now(),
      renewalMarker: marker,
    });
    return coordinator;
  }

  it("marks a request while it is in flight and clears the mark when the answer arrives", async () => {
    const state = fakeMarker(null);
    const coordinator = coordinatorWith(state.marker, "m1");
    const login = coordinator.login({
      email: "user@example.test",
      password: "correct horse battery",
    });
    await vi.advanceTimersByTimeAsync(1); // the lock is taken, the request has left
    expect(state.value).not.toBeNull();
    await settle();
    await login;
    expect(state.value).toBeNull();
    expect(state.log).toEqual(["set", "clear"]);
    coordinator.dispose();
  });

  it("waits for the orphaned renewal to rotate the cookie, then renews with the new one", async () => {
    const first = openTab("gone");
    await signIn(first);
    const calls = server.stats.refreshCalls;
    // A page that is gone started a renewal 100 ms ago; it has not landed yet.
    const state = fakeMarker(Date.now() - 100);
    const coordinator = coordinatorWith(state.marker, "next");
    const renewal = coordinator.refresh();
    await vi.advanceTimersByTimeAsync(300);
    expect(server.stats.refreshCalls).toBe(calls); // still waiting: nothing was sent
    // The orphaned request lands: the server rotated, the browser stored the new cookies.
    const orphan = server.fetch("/v1/auth/refresh", {
      method: "POST",
      headers: { "X-CSRF-Token": server.jar.csrf ?? "" },
    });
    await settle();
    expect((await orphan).status).toBe(200);
    await settle(200);
    await renewal;
    expect(server.stats.refreshCalls).toBe(calls + 2); // the orphan's, then ours
    expect(server.stats.reuseDetected).toBe(0);
    expect(coordinator.tokens.get()).not.toBeNull();
    expect(state.value).toBeNull();
    coordinator.dispose();
  });

  it("stops waiting after the limit and renews anyway", async () => {
    const first = openTab("gone");
    await signIn(first);
    const calls = server.stats.refreshCalls;
    const state = fakeMarker(Date.now());
    const coordinator = coordinatorWith(state.marker, "next");
    const renewal = coordinator.refresh();
    await vi.advanceTimersByTimeAsync(ORPHANED_RENEWAL_WAIT_MS - 200);
    expect(server.stats.refreshCalls).toBe(calls);
    await vi.advanceTimersByTimeAsync(400);
    await settle();
    await renewal;
    expect(server.stats.refreshCalls).toBe(calls + 1);
    expect(coordinator.tokens.get()).not.toBeNull();
    coordinator.dispose();
  });

  it("does not wait for a stale marker, a marker from the future, or no marker", async () => {
    const first = openTab("gone");
    await signIn(first);
    for (const initial of [null, Date.now() - ORPHANED_RENEWAL_WAIT_MS - 1, Date.now() + 60_000]) {
      const calls = server.stats.refreshCalls;
      const state = fakeMarker(initial);
      const coordinator = coordinatorWith(state.marker, `n${String(initial)}`);
      const renewal = coordinator.refresh();
      await settle();
      await renewal;
      expect(server.stats.refreshCalls).toBe(calls + 1);
      coordinator.dispose();
    }
    expect(server.stats.reuseDetected).toBe(0);
  });
});

describe("two tabs", () => {
  it("stay signed in through many proactive refresh cycles without reuse detection", async () => {
    server.expiresIn = 60; // refresh 15 s before expiry: every 45 s per tab
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;

    await vi.advanceTimersByTimeAsync(10 * 60_000); // ten minutes: ~13 cycles per tab
    expect(t1.coordinator.refreshCount).toBeGreaterThanOrEqual(12);
    expect(t2.coordinator.refreshCount).toBeGreaterThanOrEqual(12);
    expect(server.stats.reuseDetected).toBe(0);
    expect(server.stats.maxRefreshInflight).toBe(1);
    expect(server.liveSessions()).toHaveLength(1);
    for (const tab of [t1, t2]) {
      const me = tab.api.get<{ tenant: { id: string } }>("/v1/me");
      await settle();
      expect((await me).tenant.id).toBe(TENANTS.a.id);
    }
  });

  it("serializes simultaneous refreshes across tabs (never two in flight)", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    const all = [];
    for (let i = 0; i < 5; i += 1) {
      all.push(t1.coordinator.refresh(), t2.coordinator.refresh());
    }
    await settle(500);
    await Promise.all(all);
    expect(server.stats.maxRefreshInflight).toBe(1);
    expect(server.stats.reuseDetected).toBe(0);
    expect(server.stats.csrfFailures).toBe(0);
  });

  it("NEGATIVE CONTROL: without a shared lock, concurrent refreshes trigger reuse revocation", async () => {
    const t1 = openTab("t1", localMutex());
    await signIn(t1);
    const t2 = openTab("t2", localMutex());
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    const both = Promise.allSettled([t1.coordinator.refresh(), t2.coordinator.refresh()]);
    await settle(200);
    await both;
    expect(server.stats.reuseDetected).toBe(1); // the harness really detects the failure mode
    expect(server.liveSessions()).toHaveLength(0);
  });

  it("a tab that closes while holding the lock does not block the other tab", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    // t1 takes the lock and its refresh request never leaves (tab closing).
    server.hang = { path: "/v1/auth/refresh", afterServerProcessing: false };
    void t1.coordinator.refresh().catch(() => undefined);
    await settle(1);
    expect(hub.holder).toBe("t1");
    const waiting = t2.coordinator.refresh();
    await settle(100);
    hub.closeTab("t1"); // the browser releases the closed tab's lock
    server.hang = null;
    await settle(100);
    await expect(waiting).resolves.toBeUndefined();
    expect(server.stats.reuseDetected).toBe(0);
    expect(t2.tokens.get()).not.toBeNull();
  });

  it("a tab closing after the server rotated ends the session safely (no silent reuse)", async () => {
    // Documented edge case: the rotation happened but the closing tab never stored the new cookie.
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    const staleCookie = server.jar;
    server.hang = { path: "/v1/auth/refresh", afterServerProcessing: true };
    void t1.coordinator.refresh().catch(() => undefined);
    await settle(20);
    server.jar = staleCookie; // the browser never received the rotated cookie
    hub.closeTab("t1");
    server.hang = null;
    const after = t2.coordinator.refresh();
    const assertion = expect(after).rejects.toMatchObject({ kind: "session-ended" });
    await settle(100);
    await assertion;
    expect(server.stats.reuseDetected).toBe(1);
    expect(t2.events).toContainEqual({ type: "ended", reason: "expired", remote: false });
  });

  it("propagates logout to the other tab without any network call from it", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    const calls = server.stats.refreshCalls;
    const out = t1.coordinator.logout();
    await settle();
    await expect(out).resolves.toEqual({ serverConfirmed: true });
    await settle();
    expect(t2.tokens.get()).toBeNull();
    expect(t2.events).toContainEqual({ type: "ended", reason: "logged-out", remote: true });
    expect(server.stats.refreshCalls).toBe(calls);
    expect(server.liveSessions()).toHaveLength(0);
  });

  it("a refresh failure in one tab ends the session in every tab", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    server.revokeAll();
    const r = t1.coordinator.refresh().catch((e: ApiError) => e.kind);
    await settle(100);
    expect(await r).toBe("session-ended");
    expect(t2.tokens.get()).toBeNull();
    expect(t2.events).toContainEqual({ type: "ended", reason: "expired", remote: true });
  });

  it("never broadcasts tokens or other secrets", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    const r = t1.coordinator.refresh();
    await settle();
    await r;
    const s = t1.coordinator.switchTenant(TENANTS.b.id);
    await settle(200);
    await s;
    const secrets = secretsSeen();
    expect(bus.sent.length).toBeGreaterThan(0);
    for (const message of bus.sent) {
      const text = JSON.stringify(message);
      for (const secret of secrets) expect(text).not.toContain(secret);
      expect(Object.keys(message as object).sort()).toEqual(
        expect.arrayContaining(["from", "type", "v"]),
      );
      for (const key of Object.keys(message as object)) {
        expect(["v", "type", "from", "tenantId", "startedAt"]).toContain(key);
      }
    }
  });
});

describe("workspace switching across tabs", () => {
  async function twoTabs() {
    const t1 = openTab("t1");
    await signIn(t1);
    const t2 = openTab("t2");
    const boot = t2.coordinator.bootstrap();
    await settle();
    await boot;
    return [t1, t2] as const;
  }

  it("moves the other tab to the new workspace and changes its epoch", async () => {
    const [t1, t2] = await twoTabs();
    const epoch2 = t2.tokens.epoch;
    const s = t1.coordinator.switchTenant(TENANTS.b.id);
    await settle(200);
    await s;
    expect(t1.tokens.get()?.tenantId).toBe(TENANTS.b.id);
    expect(t2.tokens.get()?.tenantId).toBe(TENANTS.b.id);
    expect(t2.tokens.epoch).toBeGreaterThan(epoch2);
    expect(t2.events).toContainEqual({
      type: "session-replaced",
      remote: true,
      tenantId: TENANTS.b.id,
    });
    expect(server.liveSessions().map((x) => x.tenantId)).toEqual([TENANTS.b.id]);
    expect(server.stats.reuseDetected).toBe(0);
  });

  it("drops an in-flight response of the old workspace instead of delivering it", async () => {
    const [t1, t2] = await twoTabs();
    server.slowPaths = { "/v1/echo": 2_000 };
    const stale = t2.api.get("/v1/echo"); // authorized under workspace A, answers late
    const assertion = expect(stale).rejects.toMatchObject({ kind: "stale" });
    await settle(1);
    const s = t1.coordinator.switchTenant(TENANTS.b.id);
    await settle(500);
    await s;
    expect(t2.tokens.get()?.tenantId).toBe(TENANTS.b.id); // t2 moved before the answer arrived
    await settle(2_000);
    await assertion;
  });

  it("does not retry an old-workspace request with the new workspace's token", async () => {
    const [t1, t2] = await twoTabs();
    bus.dropping = true; // t2 misses the broadcast entirely
    const s = t1.coordinator.switchTenant(TENANTS.b.id);
    await settle(200);
    await s;
    expect(t2.tokens.get()?.tenantId).toBe(TENANTS.a.id); // not yet noticed
    const call = t2.api.get<{ tenantId: string }>("/v1/echo");
    const assertion = expect(call).rejects.toMatchObject({ kind: "stale" });
    await settle(200);
    await assertion; // 401 → refresh → new session (B): the A request is NOT replayed against B
    expect(t2.tokens.get()?.tenantId).toBe(TENANTS.b.id);
    expect(t2.events).toContainEqual({
      type: "session-replaced",
      remote: true,
      tenantId: TENANTS.b.id,
    });
  });

  it("simultaneous switches from two tabs serialize: both tabs end in one workspace, one live session", async () => {
    const [t1, t2] = await twoTabs();
    const s1 = t1.coordinator.switchTenant(TENANTS.b.id);
    const s2 = t2.coordinator.switchTenant(TENANTS.c.id);
    await settle(1000);
    await Promise.all([s1, s2]);
    await settle(200);
    const final = server.currentSession()!;
    expect(server.liveSessions()).toEqual([final]);
    expect(t1.tokens.get()?.tenantId).toBe(final.tenantId);
    expect(t2.tokens.get()?.tenantId).toBe(final.tenantId);
    expect(final.tenantId).toBe(TENANTS.c.id); // the later explicit choice wins
    expect(server.stats.reuseDetected).toBe(0);
    expect(hub.maxHolders).toBe(1);
  });

  it("rejects a workspace the user does not belong to and keeps the session", async () => {
    const [t1] = await twoTabs();
    server.memberships = [TENANTS.a.id, TENANTS.b.id];
    const s = t1.coordinator.switchTenant(TENANTS.c.id);
    const assertion = expect(s).rejects.toMatchObject({ status: 404 });
    await settle(200);
    await assertion;
    expect(t1.tokens.get()?.tenantId).toBe(TENANTS.a.id);
    expect(server.liveSessions()).toHaveLength(1);
  });
});

describe("lock acquisition", () => {
  it("gives up with LockTimeoutError when the lock is never released", async () => {
    const t1 = openTab("t1");
    await signIn(t1);
    server.hang = { path: "/v1/auth/refresh", afterServerProcessing: false };
    void t1.coordinator.refresh().catch(() => undefined); // holds the lock forever (hung request)
    await settle(1);
    const other = webLocksMutex(hub.view("t2"), "nexus-session", 1_000);
    const attempt = other.run(async () => "never");
    const assertion = expect(attempt).rejects.toBeInstanceOf(LockTimeoutError);
    await vi.advanceTimersByTimeAsync(1_100);
    await assertion;
  });
});
