/**
 * An in-memory model of the identity endpoints, faithful to the backend rules that matter for the
 * session protocol (backend/src/nexus/modules/identity/service.py):
 * - refresh ROTATES the refresh token; presenting a used token revokes the whole session;
 * - refresh and logout require X-CSRF-Token equal to the CSRF cookie;
 * - switch-tenant opens a new session and revokes the old one;
 * - every bearer request checks that the session is still live.
 * Plus a shared cookie jar (one browser profile), artificial latency, and concurrency counters.
 */
import type { ChannelLike } from "@/auth/channel";
import type { LockManagerLike } from "@/auth/mutex";
import type { UploadTransport } from "@/api/upload";
import { FakeDocuments, type Caller } from "./fakeDocuments";
import { FakeManagement } from "./fakeManagement";
import { FakeConversations } from "./fakeConversations";
import { FakeRag } from "./fakeRag";
import { FakeAgents } from "./fakeAgents";

interface Session {
  id: string;
  tenantId: string;
  userId: string;
  revoked: boolean;
}

export const TENANTS = {
  a: { id: "aaaaaaaa-0000-4000-8000-000000000001", slug: "acme", name: "Acme" },
  b: { id: "bbbbbbbb-0000-4000-8000-000000000002", slug: "beta", name: "Beta" },
  c: { id: "cccccccc-0000-4000-8000-000000000003", slug: "gamma", name: "Gamma" },
} as const;

export const USER_ID = "99999999-0000-4000-8000-000000000009";

function b64url(value: unknown): string {
  return btoa(JSON.stringify(value)).replace(/=+$/, "").replace(/\+/g, "-").replace(/\//g, "_");
}

export class FakeBackend {
  jar: { refresh?: string; csrf?: string } = {};
  sessions = new Map<string, Session>();
  refreshTokens = new Map<string, { sessionId: string; used: boolean }>();
  counter = 0;
  latencyMs = 5;
  /** Extra latency per path prefix (e.g. a slow data request racing a workspace switch). */
  slowPaths: Record<string, number> = {};
  expiresIn = 900;
  /** Observability for assertions. */
  stats = {
    refreshCalls: 0,
    refreshInflight: 0,
    maxRefreshInflight: 0,
    reuseDetected: 0,
    csrfFailures: 0,
  };
  /** Requests (path) that should never answer (simulates a tab closing mid-request). */
  hang: { path: string; afterServerProcessing: boolean } | null = null;
  documents = new FakeDocuments();
  rag = new FakeRag();
  /** Phase 3: saved conversations; answers come from `rag` above. */
  conversations = new FakeConversations(this.rag);
  management = new FakeManagement();
  /** Agents, runs, approvals, tools, provider health and the admin overview. */
  agents = new FakeAgents();
  /** Every request as "METHOD /pathname" (to count polls). */
  calls: string[] = [];
  /** One-shot canned responses by "METHOD path" (error-state tests). */
  overrides: Record<string, () => Response> = {};
  /** Invitation tokens that are accepted, mapped to the workspace they join. */
  invitations: Record<string, string> = { "invite-token-ok": TENANTS.b.id };
  /** Bodies received, by path (to assert what the client sent). */
  received: Record<string, unknown[]> = {};
  role = "owner";
  permissions = [
    "tenant:read",
    "members:read",
    "documents:read",
    "documents:write",
    "chat:use",
    "gateway:use",
    "audit:read",
    "tenant:update",
    "tenant:transfer_ownership", // owners only (the default fake user is an owner)
  ];
  memberships: string[] = [TENANTS.a.id, TENANTS.b.id, TENANTS.c.id];

  #id(prefix: string): string {
    this.counter += 1;
    return `${prefix}-${this.counter.toString().padStart(4, "0")}`;
  }

  #sid(): string {
    this.counter += 1;
    return `00000000-0000-4000-8000-${this.counter.toString().padStart(12, "0")}`;
  }

  #accessToken(session: Session): string {
    return `${b64url({ alg: "EdDSA" })}.${b64url({
      sub: session.userId,
      tid: session.tenantId,
      sid: session.id,
      exp: Math.floor(Date.now() / 1000) + this.expiresIn,
      jti: this.#id("jti"),
    })}.valid`;
  }

  #openSession(tenantId: string): { session: Session; body: Record<string, unknown> } {
    const session: Session = { id: this.#sid(), tenantId, userId: USER_ID, revoked: false };
    this.sessions.set(session.id, session);
    if (!this.management.members.some((m) => m.tenantId === tenantId && m.user.id === USER_ID)) {
      this.management.addMember(
        tenantId,
        { id: USER_ID, email: "user@example.test", full_name: "Test User" },
        this.role,
      );
    }
    this.management.audit = (caller, action, resourceType, resourceId, details = {}) =>
      this.documents.record(caller, action, resourceType, resourceId, details);
    const refresh = this.#id("refresh");
    this.refreshTokens.set(refresh, { sessionId: session.id, used: false });
    this.jar = { refresh, csrf: this.#id("csrf") };
    return { session, body: this.#sessionBody(session) };
  }

  #tenantOut(id: string) {
    const t = Object.values(TENANTS).find((x) => x.id === id)!;
    return { id: t.id, slug: t.slug, name: t.name, role: this.role };
  }

  #sessionBody(session: Session) {
    return {
      access_token: this.#accessToken(session),
      token_type: "Bearer",
      expires_in: this.expiresIn,
      csrf_token: this.jar.csrf,
      user: { id: USER_ID, email: "user@example.test", full_name: "Test User" },
      tenant: this.#tenantOut(session.tenantId),
      tenants: this.memberships.map((id) => this.#tenantOut(id)),
    };
  }

  /** Server-side state of the session the current cookie belongs to. */
  currentSession(): Session | undefined {
    const ref = this.jar.refresh ? this.refreshTokens.get(this.jar.refresh) : undefined;
    return ref ? this.sessions.get(ref.sessionId) : undefined;
  }

  liveSessions(): Session[] {
    return [...this.sessions.values()].filter((s) => !s.revoked);
  }

  revokeAll(): void {
    for (const s of this.sessions.values()) s.revoked = true;
  }

  #bearerSession(headers: Headers): Session | null {
    const auth = headers.get("authorization") ?? "";
    const token = auth.replace(/^Bearer /, "");
    const [, payload, sig] = token.split(".");
    if (!payload || sig !== "valid") return null;
    const claims = JSON.parse(atob(payload.replace(/-/g, "+").replace(/_/g, "/"))) as {
      sid: string;
    };
    const session = this.sessions.get(claims.sid);
    return session && !session.revoked ? session : null;
  }

  #json(status: number, body?: unknown): Response {
    return new Response(body === undefined ? null : JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json", "x-request-id": this.#id("req") },
    });
  }

  #problem(status: number): Response {
    return problemResponse(status);
  }

  /** Server latency. Rejects like fetch does when the caller aborts while waiting. */
  #delay(path = "", signal?: AbortSignal | null): Promise<void> {
    const extra =
      Object.entries(this.slowPaths).find(([prefix]) => path.startsWith(prefix))?.[1] ?? 0;
    return new Promise((resolve, reject) => {
      const abort = () => {
        clearTimeout(timer);
        reject(new DOMException("Aborted", "AbortError"));
      };
      const timer = setTimeout(() => {
        signal?.removeEventListener("abort", abort);
        resolve();
      }, this.latencyMs + extra);
      if (signal?.aborted) abort();
      else signal?.addEventListener("abort", abort, { once: true });
    });
  }

  #caller(session: Session): Caller {
    return { tenantId: session.tenantId, userId: session.userId, permissions: this.permissions };
  }

  /** The upload endpoint for DocumentUploader (replaces XMLHttpRequest in tests). */
  readonly uploadTransport: UploadTransport = (request) => {
    const session = this.#bearerSession(new Headers(request.headers));
    this.calls.push("POST /v1/documents");
    return this.documents.upload(request, session ? this.#caller(session) : null, this.latencyMs);
  };

  readonly fetch: typeof fetch = async (input, init) => {
    const path =
      typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
    const method = (init?.method ?? "GET").toUpperCase();
    const headers = new Headers(init?.headers);
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    const [pathname = path, queryString = ""] = path.split("?");
    (this.received[path] ??= []).push(body);
    this.calls.push(`${method} ${pathname}`);
    const overrideKey =
      `${method} ${path}` in this.overrides ? `${method} ${path}` : `${method} ${pathname}`;
    const override = this.overrides[overrideKey];
    if (override) {
      delete this.overrides[overrideKey];
      await this.#delay();
      return override();
    }
    const hang = this.hang && path.startsWith(this.hang.path) ? this.hang : null;
    if (hang && !hang.afterServerProcessing) return new Promise<Response>(() => {});

    let response: Response;
    if (path === "/v1/auth/refresh" && method === "POST") {
      this.stats.refreshCalls += 1;
      this.stats.refreshInflight += 1;
      this.stats.maxRefreshInflight = Math.max(
        this.stats.maxRefreshInflight,
        this.stats.refreshInflight,
      );
      // Snapshot what the browser sent at request time, then simulate server latency.
      const sentCookie = this.jar.refresh;
      const sentCsrfCookie = this.jar.csrf;
      await this.#delay();
      this.stats.refreshInflight -= 1;
      if (!headers.get("x-csrf-token") || headers.get("x-csrf-token") !== sentCsrfCookie) {
        this.stats.csrfFailures += 1;
        response = this.#problem(403);
      } else {
        const ref = sentCookie ? this.refreshTokens.get(sentCookie) : undefined;
        const session = ref ? this.sessions.get(ref.sessionId) : undefined;
        if (!ref || !session) {
          response = this.#problem(401);
        } else if (ref.used) {
          this.stats.reuseDetected += 1;
          session.revoked = true;
          response = this.#problem(401);
        } else if (session.revoked) {
          response = this.#problem(401);
        } else {
          ref.used = true;
          const next = this.#id("refresh");
          this.refreshTokens.set(next, { sessionId: session.id, used: false });
          this.jar = { refresh: next, csrf: this.#id("csrf") };
          response = this.#json(200, {
            access_token: this.#accessToken(session),
            token_type: "Bearer",
            expires_in: this.expiresIn,
            csrf_token: this.jar.csrf,
          });
        }
      }
    } else if (path === "/v1/auth/login" && method === "POST") {
      await this.#delay();
      response =
        body.password === "correct horse battery"
          ? this.#json(200, this.#openSession(TENANTS.a.id).body)
          : this.#problem(401);
    } else if (path === "/v1/invitations/accept" && method === "POST") {
      await this.#delay();
      const tenant = this.invitations[String(body.token)];
      response = tenant ? this.#json(200, this.#openSession(tenant).body) : this.#problem(400);
    } else if (path === "/v1/auth/switch-tenant" && method === "POST") {
      await this.#delay();
      const current = this.#bearerSession(headers);
      if (!current) {
        response = this.#problem(401);
      } else if (!this.memberships.includes(String(body.tenant_id))) {
        response = this.#problem(404);
      } else {
        const opened = this.#openSession(String(body.tenant_id));
        current.revoked = true;
        response = this.#json(200, opened.body);
      }
    } else if (path === "/v1/auth/logout" && method === "POST") {
      await this.#delay();
      if (headers.get("x-csrf-token") !== this.jar.csrf) {
        response = this.#problem(403);
      } else {
        const s = this.currentSession();
        if (s) s.revoked = true;
        this.jar = {};
        response = new Response(null, { status: 204 });
      }
    } else if (path === "/v1/me" && method === "GET") {
      await this.#delay();
      const session = this.#bearerSession(headers);
      response = session
        ? this.#json(200, {
            user: { id: USER_ID, email: "user@example.test", full_name: "Test User" },
            tenant: this.#tenantOut(session.tenantId),
            role: this.role,
            permissions: this.permissions,
            tenants: this.memberships.map((id) => this.#tenantOut(id)),
          })
        : this.#problem(401);
    } else {
      // Authorization is checked on arrival; the (slow) response is produced afterwards.
      const session = this.#bearerSession(headers);
      await this.#delay(path, init?.signal);
      if (!session) {
        response = this.#problem(401);
      } else {
        const askMatch = /^\/v1\/conversations\/([^/]+)\/messages$/.exec(pathname);
        if (askMatch?.[1] && method === "POST") {
          const caller = this.#caller(session);
          const outcome = this.conversations.ask(
            askMatch[1],
            body,
            caller,
            this.documents.visible(caller.tenantId),
          );
          if (outcome === "network") throw new TypeError("Failed to fetch");
          if ("stream" in outcome) {
            return new Response(outcome.stream, {
              status: 200,
              headers: { "content-type": "text/event-stream", "x-request-id": this.#id("req") },
            });
          }
          const problemHeaders: Record<string, string> = {
            "content-type": "application/problem+json",
            "x-request-id": this.#id("req"),
          };
          if (this.rag.lastRetryAfter !== null)
            problemHeaders["retry-after"] = String(this.rag.lastRetryAfter);
          return new Response(JSON.stringify(outcome.body), {
            status: outcome.status,
            headers: problemHeaders,
          });
        }
        const conversationReply = this.conversations.handle(
          method,
          pathname,
          body,
          this.#caller(session),
        );
        if (conversationReply) {
          return conversationReply.status === 204
            ? new Response(null, { status: 204 })
            : new Response(JSON.stringify(conversationReply.body), {
                status: conversationReply.status,
                headers: {
                  "content-type":
                    conversationReply.status < 400
                      ? "application/json"
                      : "application/problem+json",
                },
              });
        }
        if (pathname === "/v1/rag/query" && method === "POST") {
          const caller = this.#caller(session);
          const outcome = this.rag.query(body, caller, this.documents.visible(caller.tenantId));
          if (outcome === "network") throw new TypeError("Failed to fetch");
          const headers: Record<string, string> = {
            "content-type": outcome.status < 400 ? "application/json" : "application/problem+json",
            "x-request-id": this.#id("req"),
          };
          if (this.rag.lastRetryAfter !== null)
            headers["retry-after"] = String(this.rag.lastRetryAfter);
          return new Response(JSON.stringify(outcome.body), { status: outcome.status, headers });
        }
        const agentReply = this.agents.handle(
          method,
          pathname,
          new URLSearchParams(queryString),
          body,
          headers,
          { ...this.#caller(session), permissions: this.permissions },
        );
        if (agentReply) {
          return new Response(JSON.stringify(agentReply.body), {
            status: agentReply.status,
            headers: {
              "content-type":
                agentReply.status < 400 ? "application/json" : "application/problem+json",
              "x-request-id": this.#id("req"),
            },
          });
        }
        const managed = this.management.handle(
          method,
          pathname,
          new URLSearchParams(queryString),
          body,
          { ...this.#caller(session), role: this.role },
          this.#tenantOut(session.tenantId),
        );
        if (managed) {
          return managed.status === 204
            ? new Response(null, { status: 204 })
            : new Response(JSON.stringify(managed.body), {
                status: managed.status,
                headers: {
                  "content-type":
                    managed.status < 400 ? "application/json" : "application/problem+json",
                  "x-request-id": this.#id("req"),
                },
              });
        }
        const reply = this.documents.handle(
          method,
          pathname,
          new URLSearchParams(queryString),
          body,
          this.#caller(session),
        );
        response = reply
          ? reply.status === 204
            ? new Response(null, { status: 204 })
            : new Response(JSON.stringify(reply.body), {
                status: reply.status,
                headers: {
                  "content-type":
                    reply.status < 400 ? "application/json" : "application/problem+json",
                  "x-request-id": this.#id("req"),
                },
              })
          : pathname === "/v1/llm/models"
            ? this.permissions.includes("gateway:use")
              ? this.#json(200, { items: this.rag.models })
              : this.#problem(403)
            : this.#json(200, { tenantId: session.tenantId, path });
      }
    }
    if (hang) return new Promise<Response>(() => {}); // processed, but the tab never sees it
    return response;
  };
}

export function problemResponse(
  status: number,
  extra: Record<string, unknown> = {},
  headers: Record<string, string> = {},
): Response {
  return new Response(
    JSON.stringify({ type: "about:blank", title: "Error", status, detail: "Error", ...extra }),
    {
      status,
      headers: {
        "content-type": "application/problem+json",
        "x-request-id": "req-test",
        ...headers,
      },
    },
  );
}

// ----------------------------------------------------------------------------- browser fakes

/** One origin's Web Locks: exclusive, FIFO, released when the holder finishes or its tab closes. */
export class LockHub {
  #held: { tab: string; grant: number } | null = null;
  #waiters: Array<{ tab: string; start: () => void; fail: (e: unknown) => void }> = [];
  #grants = 0;
  maxHolders = 0;

  view(tab: string): LockManagerLike {
    return {
      request: <T>(
        _name: string,
        options: { signal?: AbortSignal },
        callback: (lock: unknown) => Promise<T>,
      ) =>
        new Promise<T>((resolve, reject) => {
          const waiter = {
            tab,
            fail: reject,
            start: () => {
              const grant = (this.#grants += 1);
              this.#held = { tab, grant };
              this.maxHolders = Math.max(this.maxHolders, 1);
              Promise.resolve()
                .then(() => callback({}))
                .then(resolve, reject)
                .finally(() => {
                  if (this.#held?.grant === grant) this.#release();
                });
            },
          };
          options.signal?.addEventListener("abort", () => {
            const index = this.#waiters.indexOf(waiter);
            if (index >= 0) {
              this.#waiters.splice(index, 1);
              reject(new DOMException("Aborted", "AbortError"));
            }
          });
          this.#waiters.push(waiter);
          if (!this.#held) this.#next();
        }),
    };
  }

  get holder(): string | null {
    return this.#held?.tab ?? null;
  }

  /** The browser releases a closed tab's locks and drops its queued requests. */
  closeTab(tab: string): void {
    this.#waiters = this.#waiters.filter((w) => w.tab !== tab);
    if (this.#held?.tab === tab) this.#release();
  }

  #release(): void {
    this.#held = null;
    this.#next();
  }

  #next(): void {
    const waiter = this.#waiters.shift();
    if (waiter) waiter.start();
  }
}

/** BroadcastChannel for one origin: delivers to every other channel asynchronously. */
export class Bus {
  channels = new Set<FakeChannel>();
  sent: unknown[] = [];
  dropping = false;

  open(): FakeChannel {
    const channel = new FakeChannel(this);
    this.channels.add(channel);
    return channel;
  }
}

export class FakeChannel implements ChannelLike {
  #listeners = new Set<(event: MessageEvent) => void>();
  constructor(private readonly bus: Bus) {}

  postMessage(data: unknown): void {
    this.bus.sent.push(structuredClone(data));
    if (this.bus.dropping) return;
    for (const channel of this.bus.channels) {
      if (channel === this) continue;
      const copy = structuredClone(data);
      setTimeout(() => channel.deliver(copy), 0);
    }
  }

  deliver(data: unknown): void {
    for (const listener of this.#listeners) listener(new MessageEvent("message", { data }));
  }

  addEventListener(_type: "message", listener: (event: MessageEvent) => void): void {
    this.#listeners.add(listener);
  }

  removeEventListener(_type: "message", listener: (event: MessageEvent) => void): void {
    this.#listeners.delete(listener);
  }

  close(): void {
    this.bus.channels.delete(this);
  }
}
