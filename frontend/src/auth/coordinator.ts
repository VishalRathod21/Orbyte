/**
 * Session lifecycle and cross-tab coordination (G2.15). Protocol: docs/frontend.md.
 *
 * Backend facts this design rests on (backend/src/nexus/modules/identity):
 * - The refresh token is an HttpOnly cookie shared by every tab. Each refresh ROTATES it, and
 *   presenting an already-rotated token revokes the whole session (no grace window).
 * - Refresh and logout need `X-CSRF-Token` equal to the JS-readable CSRF cookie, which the server
 *   also rotates on every refresh.
 * - A workspace switch opens a NEW session and revokes the old one; the access token carries the
 *   session id (`sid`) and workspace id (`tid`).
 *
 * Rules:
 * 1. Every request that presents or replaces the refresh cookie runs inside one exclusive lock
 *    (Web Locks "nexus-session"). Each tab refreshes for itself, one tab at a time, always with the
 *    cookie the previous holder left behind, so a rotated token is never presented twice.
 * 2. Within a tab, concurrent callers share one in-flight refresh (single flight).
 * 3. Tokens are never broadcast. BroadcastChannel only carries event names ("refreshed",
 *    "session-changed", "logged-out", "ended"); a tab that needs a token gets its own by refreshing.
 * 4. Correctness never depends on a message arriving: a replaced session shows up as a new `sid`
 *    on the next refresh, a revoked one as a 401, and a logout as a missing CSRF cookie.
 */
import { ApiError, errorFromResponse } from "@/api/errors";
import type { SessionResponse } from "@/api/types";
import type { SessionChannel, SessionMessage } from "./channel";
import type { SessionMutex } from "./mutex";
import type { TabGuard } from "./tabGuard";
import { noRenewalMarker, type RenewalMarker } from "./renewalMarker";
import { TokenStore, type AccessGrant } from "./tokenStore";

export type EndReason = "expired" | "logged-out";

export type CoordinatorEvent =
  /** The session is over (this tab or another). */
  | { type: "ended"; reason: EndReason; remote: boolean }
  /** A different session replaced ours (switch or login), here or in another tab. */
  | { type: "session-replaced"; remote: boolean; tenantId: string }
  /** Proactive renewal health, for the "reconnecting" banner. */
  | { type: "renewal"; ok: boolean };

export interface CoordinatorOptions {
  fetch: typeof fetch;
  tokens: TokenStore;
  mutex: SessionMutex;
  channel: SessionChannel;
  readCsrf: () => string | null;
  now?: () => number;
  /** Present only in single-tab mode (no Web Locks). */
  guard?: TabGuard | null;
  requestTimeoutMs?: number;
  /** Cross-tab record of a renewal in flight (renewalMarker.ts). Default: none. */
  renewalMarker?: RenewalMarker;
}

/**
 * How long a renewal waits for one that was started by a page that is gone. Long enough for a
 * request on a slow connection; a renewal that is still unanswered after this is treated as lost.
 */
export const ORPHANED_RENEWAL_WAIT_MS = 2_000;
const ORPHAN_POLL_MS = 40;

/** Refresh a little before expiry: 60 s, or a quarter of short lifetimes. */
export function refreshLeadMs(expiresInSeconds: number): number {
  return Math.min(60_000, (expiresInSeconds * 1000) / 4);
}

/** Backoff for failed proactive renewals (network, 429, 503). */
export const RENEWAL_RETRY_MS = [5_000, 15_000, 30_000, 60_000] as const;

/** Loop guard: refresh network calls allowed per tab per minute. */
export const MAX_REFRESHES_PER_MINUTE = 8;

const JSON_HEADERS = { Accept: "application/json", "Content-Type": "application/json" };

export function sessionEndedError(): ApiError {
  return new ApiError({ kind: "session-ended", status: 401, title: "Session ended" });
}

export class SessionCoordinator {
  readonly #fetch: typeof fetch;
  readonly tokens: TokenStore;
  readonly #mutex: SessionMutex;
  readonly #channel: SessionChannel;
  readonly #readCsrf: () => string | null;
  readonly #marker: RenewalMarker;
  readonly #now: () => number;
  readonly #guard: TabGuard | null;
  readonly #timeoutMs: number;
  readonly #listeners = new Set<(event: CoordinatorEvent) => void>();
  #inflight: Promise<void> | null = null;
  #timer: ReturnType<typeof setTimeout> | null = null;
  #retryIndex = 0;
  #recentRefreshes: number[] = [];
  #unsubscribeChannel: () => void;
  /** Network refresh calls made by this tab (diagnostics and tests). */
  refreshCount = 0;

  constructor(options: CoordinatorOptions) {
    this.#fetch = options.fetch;
    this.tokens = options.tokens;
    this.#mutex = options.mutex;
    this.#channel = options.channel;
    this.#readCsrf = options.readCsrf;
    this.#now = options.now ?? Date.now;
    this.#guard = options.guard ?? null;
    this.#timeoutMs = options.requestTimeoutMs ?? 20_000;
    this.#marker = options.renewalMarker ?? noRenewalMarker;
    this.#unsubscribeChannel = this.#channel.subscribe((m) => this.#onMessage(m));
  }

  get crossTab(): boolean {
    return this.#mutex.crossTab;
  }

  subscribe(listener: (event: CoordinatorEvent) => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  dispose(): void {
    this.#clearTimer();
    this.#unsubscribeChannel();
  }

  // ------------------------------------------------------------------------- session start

  /**
   * Page load: resume the session from the refresh cookie when one exists. Resolves true when a
   * session was established, false when the user must sign in. Throws (ApiError) only for
   * transient failures, so the UI can offer "Try again" instead of a misleading sign-in page.
   */
  async bootstrap(): Promise<boolean> {
    if (!this.#readCsrf()) return false; // no cookie: never signed in, or signed out
    try {
      await this.refresh();
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.kind === "session-ended") return false;
      throw error;
    }
  }

  login(body: unknown): Promise<SessionResponse> {
    return this.#establish("/v1/auth/login", body);
  }

  signup(body: unknown): Promise<SessionResponse> {
    return this.#establish("/v1/auth/signup", body);
  }

  acceptInvitation(body: unknown): Promise<SessionResponse> {
    return this.#establish("/v1/invitations/accept", body);
  }

  // ------------------------------------------------------------------------- refresh

  /** Single flight per tab; serialized across tabs by the session lock. */
  refresh(): Promise<void> {
    if (!this.#inflight) {
      this.#inflight = this.#mutex
        .run(() => this.#refreshLocked())
        .finally(() => {
          this.#inflight = null;
        });
    }
    return this.#inflight;
  }

  /** Call only while holding the session lock. */
  async #refreshLocked(): Promise<void> {
    if (this.#guard && !this.#guard.isActive) {
      throw new ApiError({ kind: "network", title: "Orbyte is open in another tab" });
    }
    const now = this.#now();
    this.#recentRefreshes = this.#recentRefreshes.filter((t) => now - t < 60_000);
    if (this.#recentRefreshes.length >= MAX_REFRESHES_PER_MINUTE) {
      throw new ApiError({ kind: "network", title: "Too many session renewals" });
    }
    await this.#awaitOrphanedRenewal();
    // Read inside the lock: the previous holder may have just rotated it.
    const csrf = this.#readCsrf();
    if (!csrf) {
      this.#end("expired", false);
      throw sessionEndedError();
    }
    this.#recentRefreshes.push(now);
    this.refreshCount += 1;
    const response = await this.#send("/v1/auth/refresh", {
      method: "POST",
      headers: { Accept: "application/json", "X-CSRF-Token": csrf },
    });
    if (response.status === 401 || response.status === 403) {
      // 401: unknown, expired, revoked or reused token. 403: CSRF check failed. Neither can be
      // fixed by retrying, and retrying a refresh is exactly what reuse detection punishes.
      this.#end("expired", false);
      throw sessionEndedError();
    }
    if (!response.ok) throw await errorFromResponse(response);
    const grant = TokenStore.grantFrom(await response.json(), this.#now());
    if (!grant) {
      this.#end("expired", false);
      throw sessionEndedError();
    }
    const previous = this.tokens.get();
    this.#adopt(grant);
    this.#channel.post({ type: "refreshed" });
    if (previous && previous.sessionId !== grant.sessionId) {
      // Another tab switched workspace or signed in: the cookie now belongs to a new session.
      this.#emit({ type: "session-replaced", remote: true, tenantId: grant.tenantId });
    }
  }

  /**
   * Call only while holding the session lock. If a marker exists, the request that set it is
   * not ours and not a live tab's (that tab would hold the lock): its page was left while the
   * request was in flight. The request itself continues (`keepalive`) and is about to rotate
   * the cookie. Renewing now with the same token would be revoked as reuse, so wait until the
   * cookie changes (the CSRF cookie is reissued with every rotation) or the wait runs out.
   * Costs nothing unless a page was abandoned mid-renewal moments ago.
   */
  async #awaitOrphanedRenewal(): Promise<void> {
    const startedAt = this.#marker.read();
    if (startedAt === null) return;
    const seen = this.#readCsrf();
    for (;;) {
      const age = this.#now() - startedAt;
      if (age < 0 || age >= ORPHANED_RENEWAL_WAIT_MS) break; // stale, or a clock change
      if (this.#readCsrf() !== seen) break; // the orphaned renewal landed
      await new Promise((resolve) => setTimeout(resolve, ORPHAN_POLL_MS));
    }
    this.#marker.clear();
  }

  // ------------------------------------------------------------------------- switch, logout

  /**
   * Switch workspace. The backend opens a new session and revokes the old one. If another tab
   * already replaced our session, the first attempt gets 401: adopt the current session (refresh
   * inside the same lock) and retry once with its token, so the latest explicit choice wins and
   * no rotated token is ever reused.
   */
  switchTenant(tenantId: string): Promise<void> {
    return this.#mutex.run(async () => {
      for (let attempt = 0; attempt < 2; attempt += 1) {
        const current = this.tokens.get();
        if (!current) throw sessionEndedError();
        if (current.tenantId === tenantId) return; // already there (another tab got there first)
        const response = await this.#send("/v1/auth/switch-tenant", {
          method: "POST",
          headers: { ...JSON_HEADERS, Authorization: `Bearer ${current.accessToken}` },
          body: JSON.stringify({ tenant_id: tenantId }),
        });
        if (response.ok) {
          const grant = this.#grantOrThrow(await response.json());
          this.#adopt(grant);
          this.#channel.post({ type: "session-changed", tenantId: grant.tenantId });
          this.#emit({
            type: "session-replaced",
            remote: false,
            tenantId: grant.tenantId,
          });
          return;
        }
        if (response.status === 401 && attempt === 0) {
          await this.#refreshLocked();
          continue;
        }
        throw await errorFromResponse(response);
      }
      throw sessionEndedError();
    });
  }

  /**
   * Sign out everywhere in this browser. Local state is cleared even when the server can't be
   * reached; the result says whether the server confirmed (so the UI can say so honestly).
   */
  logout(): Promise<{ serverConfirmed: boolean }> {
    return this.#mutex.run(async () => {
      const csrf = this.#readCsrf();
      let serverConfirmed = false;
      if (csrf) {
        try {
          const response = await this.#send("/v1/auth/logout", {
            method: "POST",
            headers: { "X-CSRF-Token": csrf },
          });
          // 401: the session was already gone, which is the outcome logout wants.
          serverConfirmed = response.ok || response.status === 401;
        } catch {
          serverConfirmed = false;
        }
      } else {
        serverConfirmed = true; // no cookie: nothing left on the server to end
      }
      this.#end("logged-out", false);
      return { serverConfirmed };
    });
  }

  /** The API rejected a freshly refreshed token: the session is unusable. */
  expire(): void {
    if (this.tokens.get()) this.#end("expired", false);
  }

  /** Call when the tab becomes visible: catch up on anything missed while hidden. */
  onVisible(): void {
    const grant = this.tokens.get();
    if (!grant) return;
    if (!this.#readCsrf()) {
      // Cookie gone: signed out (or expired) while this tab was in the background.
      this.#end("expired", true);
      return;
    }
    if (grant.expiresAt - this.#now() < 120_000) this.refresh().catch(() => undefined);
  }

  // ------------------------------------------------------------------------- internals

  async #establish(path: string, body: unknown): Promise<SessionResponse> {
    return this.#mutex.run(async () => {
      const response = await this.#send(path, {
        method: "POST",
        headers: JSON_HEADERS,
        body: JSON.stringify(body),
      });
      if (!response.ok) throw await errorFromResponse(response);
      const data = (await response.json()) as SessionResponse;
      const previous = this.tokens.get();
      const grant = this.#grantOrThrow(data);
      this.#adopt(grant);
      this.#channel.post({ type: "session-changed", tenantId: grant.tenantId });
      if (previous && previous.sessionId !== grant.sessionId) {
        this.#emit({ type: "session-replaced", remote: false, tenantId: grant.tenantId });
      }
      return data;
    });
  }

  #grantOrThrow(body: {
    access_token: string;
    csrf_token: string;
    expires_in: number;
  }): AccessGrant {
    const grant = TokenStore.grantFrom(body, this.#now());
    if (!grant)
      throw new ApiError({ kind: "http", status: 502, title: "Invalid session response" });
    return grant;
  }

  async #send(path: string, init: RequestInit): Promise<Response> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.#timeoutMs);
    // Cleared only when a response arrives: after a network error or timeout the server may
    // still have rotated the cookie, and the next renewal should give that a moment.
    this.#marker.set(this.#now());
    try {
      const response = await this.#fetch(path, {
        ...init,
        credentials: "same-origin",
        // Every call here makes the server set or rotate the session cookie. `keepalive` lets
        // the request finish, and the browser store that cookie, even if the page is left
        // meanwhile (reload, link, closed tab). Without it a page left during its startup
        // renewal lost the rotated cookie, and the next page's renewal was revoked as token
        // reuse (G2.19). The bodies are tiny, far below the keepalive size limit.
        keepalive: true,
        signal: controller.signal,
      });
      this.#marker.clear();
      return response;
    } catch {
      throw new ApiError({ kind: "network", title: "Network error" });
    } finally {
      clearTimeout(timer);
    }
  }

  #adopt(grant: AccessGrant): void {
    this.tokens.set(grant);
    this.#retryIndex = 0;
    this.#schedule(grant);
  }

  #end(reason: EndReason, remote: boolean): void {
    this.#clearTimer();
    this.tokens.clear();
    if (!remote) this.#channel.post({ type: reason === "logged-out" ? "logged-out" : "ended" });
    this.#emit({ type: "ended", reason, remote });
  }

  #onMessage(message: SessionMessage): void {
    switch (message.type) {
      case "session-changed":
        // Another tab now owns a different session. Get our own token for it (we never receive
        // tokens over the channel). If this tab was signed out, this signs it in as well.
        this.refresh().catch(() => undefined);
        break;
      case "logged-out":
        if (this.tokens.get()) this.#end("logged-out", true);
        break;
      case "ended":
        if (this.tokens.get()) this.#end("expired", true);
        break;
      default:
        break; // "refreshed" needs nothing: our access token stays valid; presence is tabGuard's
    }
  }

  #schedule(grant: AccessGrant): void {
    this.#clearTimer();
    const delay = Math.max(1_000, grant.expiresAt - refreshLeadMs(grant.expiresIn) - this.#now());
    this.#timer = setTimeout(() => this.#renew(), delay);
  }

  #renew(): void {
    this.refresh().then(
      () => this.#emit({ type: "renewal", ok: true }),
      (error: unknown) => {
        if (error instanceof ApiError && error.kind === "session-ended") return;
        if (!this.tokens.get()) return;
        this.#emit({ type: "renewal", ok: false });
        const delay =
          RENEWAL_RETRY_MS[Math.min(this.#retryIndex, RENEWAL_RETRY_MS.length - 1)] ?? 60_000;
        this.#retryIndex += 1;
        this.#clearTimer();
        this.#timer = setTimeout(() => this.#renew(), delay);
      },
    );
  }

  #clearTimer(): void {
    if (this.#timer !== null) clearTimeout(this.#timer);
    this.#timer = null;
  }

  #emit(event: CoordinatorEvent): void {
    for (const listener of this.#listeners) listener(event);
  }
}
