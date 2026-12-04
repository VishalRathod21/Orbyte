/**
 * Serializes every operation that uses or replaces the shared refresh cookie (refresh, login,
 * signup, invitation accept, workspace switch, logout).
 *
 * - Cross-tab: the Web Locks API, lock "nexus-session". The browser releases a lock when the
 *   holding tab closes or crashes, so a closed tab never leaves a permanent lock.
 * - In-tab fallback: a promise queue. Used only with the single-tab guard (tabGuard.ts), which
 *   makes sure no second tab is refreshing; never as a silent replacement for Web Locks.
 */

export const SESSION_LOCK_NAME = "nexus-session";

/** Time to wait for the lock before giving up (the holder's own requests time out sooner). */
export const LOCK_TIMEOUT_MS = 30_000;

export class LockTimeoutError extends Error {
  constructor() {
    super("Timed out waiting for the session lock");
    this.name = "LockTimeoutError";
  }
}

export interface SessionMutex {
  /** True when the lock is shared by every tab of this origin. */
  readonly crossTab: boolean;
  run<T>(task: () => Promise<T>): Promise<T>;
}

/** The subset of LockManager we use (keeps tests independent of a DOM implementation). */
export interface LockManagerLike {
  request<T>(
    name: string,
    options: { mode: "exclusive"; signal?: AbortSignal },
    callback: (lock: unknown) => Promise<T>,
  ): Promise<T>;
}

export function webLocksMutex(
  locks: LockManagerLike,
  name: string = SESSION_LOCK_NAME,
  timeoutMs: number = LOCK_TIMEOUT_MS,
): SessionMutex {
  return {
    crossTab: true,
    async run<T>(task: () => Promise<T>): Promise<T> {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      let acquired = false;
      try {
        return await locks.request(
          name,
          { mode: "exclusive", signal: controller.signal },
          async () => {
            acquired = true;
            clearTimeout(timer);
            return task();
          },
        );
      } catch (error) {
        if (!acquired && controller.signal.aborted) throw new LockTimeoutError();
        throw error;
      } finally {
        clearTimeout(timer);
      }
    },
  };
}

export function localMutex(): SessionMutex {
  let tail: Promise<unknown> = Promise.resolve();
  return {
    crossTab: false,
    run<T>(task: () => Promise<T>): Promise<T> {
      const result = tail.then(task, task);
      tail = result.catch(() => undefined);
      return result;
    },
  };
}
