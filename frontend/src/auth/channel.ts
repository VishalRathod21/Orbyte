/**
 * Cross-tab session events over BroadcastChannel("nexus-session").
 *
 * Messages carry NO secrets: no access token, refresh token, CSRF token, user data or document
 * content. Only an event type, the sending tab's random id and, for workspace changes, the target
 * workspace id (not a secret; it is also in every URL as the slug). Tabs never rely on a message
 * arriving: every event is also detected on the next request or refresh (see coordinator.ts).
 */
export const SESSION_CHANNEL_NAME = "nexus-session";

interface Base {
  v: 1;
  /** The sending tab's random id. */
  from: string;
}

export type SessionMessage =
  // This tab rotated the shared refresh cookie. Informational only.
  | (Base & { type: "refreshed" })
  // A new session replaced the shared cookie (login, signup, invitation, workspace switch).
  | (Base & { type: "session-changed"; tenantId: string })
  // The user signed out in some tab.
  | (Base & { type: "logged-out" })
  // A refresh failed for good (revoked or expired session).
  | (Base & { type: "ended" })
  // Single-tab fallback (no Web Locks): presence and takeover.
  | (Base & { type: "hello"; startedAt: number })
  | (Base & { type: "here" })
  | (Base & { type: "takeover" });

const UUID = /^[0-9a-f-]{36}$/i;

/**
 * Validate a received message and rebuild it from the known fields only, so nothing a sender
 * adds (a token, say) can ride along. Written by hand instead of with a schema library: this
 * runs in the initial bundle, and the shapes are small and fixed.
 */
export function parseSessionMessage(data: unknown): SessionMessage | null {
  if (typeof data !== "object" || data === null) return null;
  const raw = data as Record<string, unknown>;
  const from = raw.from;
  if (raw.v !== 1 || typeof from !== "string" || from.length > 64) return null;
  switch (raw.type) {
    case "refreshed":
    case "logged-out":
    case "ended":
    case "here":
    case "takeover":
      return { v: 1, type: raw.type, from };
    case "session-changed":
      return typeof raw.tenantId === "string" && UUID.test(raw.tenantId)
        ? { v: 1, type: "session-changed", from, tenantId: raw.tenantId }
        : null;
    case "hello":
      return typeof raw.startedAt === "number" && Number.isFinite(raw.startedAt)
        ? { v: 1, type: "hello", from, startedAt: raw.startedAt }
        : null;
    default:
      return null;
  }
}

/** The same check in the result shape tests and callers already use. */
export const sessionMessageSchema = {
  safeParse(
    data: unknown,
  ): { success: true; data: SessionMessage } | { success: false; data?: undefined } {
    const message = parseSessionMessage(data);
    return message ? { success: true, data: message } : { success: false };
  },
};

/** Distributive Omit, so each union member keeps its own fields. */
type DistributiveOmit<T, K extends PropertyKey> = T extends unknown ? Omit<T, K> : never;
export type OutgoingSessionMessage = DistributiveOmit<SessionMessage, "v" | "from">;

export interface SessionChannel {
  post(message: OutgoingSessionMessage): void;
  subscribe(listener: (message: SessionMessage) => void): () => void;
  close(): void;
}

/** Minimal BroadcastChannel surface, so tests can supply an in-memory bus. */
export interface ChannelLike {
  postMessage(data: unknown): void;
  addEventListener(type: "message", listener: (event: MessageEvent) => void): void;
  removeEventListener(type: "message", listener: (event: MessageEvent) => void): void;
  close(): void;
}

export function createSessionChannel(channel: ChannelLike, tabId: string): SessionChannel {
  const listeners = new Set<(message: SessionMessage) => void>();
  const onMessage = (event: MessageEvent) => {
    const message = parseSessionMessage(event.data);
    if (!message || message.from === tabId) return; // ignore malformed and echoes
    for (const listener of listeners) listener(message);
  };
  channel.addEventListener("message", onMessage);
  return {
    post(message) {
      channel.postMessage({ ...message, v: 1, from: tabId });
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    close() {
      channel.removeEventListener("message", onMessage);
      channel.close();
    },
  };
}

/** A channel that goes nowhere, for environments without BroadcastChannel. */
export const nullChannel: SessionChannel = {
  post() {},
  subscribe() {
    return () => {};
  },
  close() {},
};
