/**
 * Builds the per-tab session runtime: token store, cross-tab primitives, coordinator, API client
 * and query client. Created once in main.tsx; tests build their own with fakes.
 *
 * Capability decision (never a silent downgrade to unsafe concurrent refresh):
 * - Web Locks available: normal multi-tab mode.
 * - No Web Locks but BroadcastChannel available: single-tab mode (tabGuard.ts).
 * - Neither: unsupported browser; the app refuses to start a session.
 */
import type { QueryClient } from "@tanstack/react-query";
import { ApiClient } from "@/api/client";
import { DocumentUploader, type UploadTransport } from "@/api/upload";
import { readCsrfCookie } from "@/lib/cookies";
import { createQueryClient } from "@/app/queryClient";
import {
  createSessionChannel,
  nullChannel,
  SESSION_CHANNEL_NAME,
  type SessionChannel,
} from "./channel";
import { SessionCoordinator } from "./coordinator";
import { localMutex, webLocksMutex, type LockManagerLike, type SessionMutex } from "./mutex";
import { TabGuard, type GuardState } from "./tabGuard";
import { browserRenewalMarker, type RenewalMarker } from "./renewalMarker";
import { TokenStore } from "./tokenStore";

export type Capability = "web-locks" | "single-tab" | "unsupported";

export interface StartResult {
  capability: Capability;
  guard: GuardState | null;
}

export interface SessionRuntime {
  tabId: string;
  capability: Capability;
  tokens: TokenStore;
  channel: SessionChannel;
  coordinator: SessionCoordinator;
  api: ApiClient;
  uploader: DocumentUploader;
  queryClient: QueryClient;
  guard: TabGuard | null;
  /** Probes other tabs in single-tab mode. Memoized: safe under StrictMode double effects. */
  start(): Promise<StartResult>;
}

export interface RuntimeEnvironment {
  fetch: typeof fetch;
  locks: LockManagerLike | undefined;
  createChannel: ((name: string) => BroadcastChannel) | undefined;
  readCsrf: () => string | null;
  now: () => number;
  /** Tests replace the XHR transport; the browser uses XMLHttpRequest. */
  uploadTransport?: UploadTransport;
  /** Tests may replace the cross-tab renewal marker; the browser uses localStorage. */
  renewalMarker?: RenewalMarker;
}

export function randomTabId(): string {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function browserEnvironment(): RuntimeEnvironment {
  return {
    fetch: window.fetch.bind(window),
    locks: typeof navigator !== "undefined" && "locks" in navigator ? navigator.locks : undefined,
    createChannel:
      typeof BroadcastChannel === "function" ? (name) => new BroadcastChannel(name) : undefined,
    readCsrf: () => readCsrfCookie(document.cookie),
    now: () => Date.now(),
  };
}

export function createSessionRuntime(
  env: RuntimeEnvironment = browserEnvironment(),
): SessionRuntime {
  const tabId = randomTabId();
  const capability: Capability = env.locks
    ? "web-locks"
    : env.createChannel
      ? "single-tab"
      : "unsupported";
  const channel = env.createChannel
    ? createSessionChannel(env.createChannel(SESSION_CHANNEL_NAME), tabId)
    : nullChannel;
  const mutex: SessionMutex = env.locks ? webLocksMutex(env.locks) : localMutex();
  const guard = capability === "single-tab" ? new TabGuard(channel, tabId, env.now()) : null;
  const tokens = new TokenStore();
  const coordinator = new SessionCoordinator({
    fetch: env.fetch,
    tokens,
    mutex,
    channel,
    readCsrf: env.readCsrf,
    now: env.now,
    guard,
    renewalMarker: env.renewalMarker ?? browserRenewalMarker(),
  });
  const queryClient = createQueryClient();
  const api = new ApiClient({
    fetch: env.fetch,
    tokens,
    refresh: () => coordinator.refresh(),
    onUnauthorized: () => coordinator.expire(),
  });

  const uploader = new DocumentUploader({
    tokens,
    refresh: () => coordinator.refresh(),
    onUnauthorized: () => coordinator.expire(),
    ...(env.uploadTransport ? { transport: env.uploadTransport } : {}),
  });

  // Workspace isolation: whenever the session identity changes (switch, sign-in, sign-out, or
  // another tab doing any of these), cancel in-flight queries and drop the whole cache before
  // anything re-renders. The API client independently refuses responses from an older epoch.
  let lastEpoch = tokens.epoch;
  tokens.subscribe(() => {
    if (tokens.epoch === lastEpoch) return;
    lastEpoch = tokens.epoch;
    void queryClient.cancelQueries();
    queryClient.clear();
  });

  let started: Promise<StartResult> | null = null;
  const start = () => {
    started ??= (async (): Promise<StartResult> => {
      if (capability === "unsupported") return { capability, guard: null };
      if (guard) return { capability, guard: await guard.start() };
      return { capability, guard: null };
    })();
    return started;
  };

  return {
    tabId,
    capability,
    tokens,
    channel,
    coordinator,
    api,
    uploader,
    queryClient,
    guard,
    start,
  };
}
