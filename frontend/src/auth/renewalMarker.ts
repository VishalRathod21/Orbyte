/**
 * "A session renewal was started at <time>" marker, shared by every tab (G2.19).
 *
 * The server rotates the refresh token on every renewal and revokes the session if an old token
 * is ever presented again, with no grace period. Tabs take turns through a Web Lock, but a lock
 * dies with its page while the page's request (sent with `keepalive`) lives on. A page that
 * starts right after another one was left (two quick reloads) would then renew with a token
 * that the orphaned request is rotating at that very moment, and lose the session.
 *
 * So each cookie-rotating request records when it started and removes the record when its
 * response arrives. A marker that is still there belongs to a request whose page is gone; the
 * next renewal waits for it (see SessionCoordinator.#awaitOrphanedRenewal).
 *
 * The value is a timestamp only: nothing about the user, the session or any token. It is the one
 * use of localStorage outside UI preferences (lint allows this file explicitly). Storage that
 * is unavailable simply disables the protection.
 */
export interface RenewalMarker {
  /** When the unfinished request started (epoch ms), or null. */
  read(): number | null;
  set(startedAt: number): void;
  clear(): void;
}

export const RENEWAL_MARKER_KEY = "nexus.session.renewing";

export const noRenewalMarker: RenewalMarker = {
  read: () => null,
  set: () => undefined,
  clear: () => undefined,
};

export function browserRenewalMarker(): RenewalMarker {
  return {
    read() {
      try {
        const raw = window.localStorage.getItem(RENEWAL_MARKER_KEY);
        const value = raw !== null && /^\d{1,16}$/.test(raw) ? Number(raw) : null;
        return value;
      } catch {
        return null;
      }
    },
    set(startedAt) {
      try {
        window.localStorage.setItem(RENEWAL_MARKER_KEY, String(Math.trunc(startedAt)));
      } catch {
        // storage unavailable: no protection, no failure
      }
    },
    clear() {
      try {
        window.localStorage.removeItem(RENEWAL_MARKER_KEY);
      } catch {
        // ignore
      }
    },
  };
}
