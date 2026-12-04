/**
 * Single-tab mode, used only when the Web Locks API is unavailable (old browsers, or a page
 * served over plain HTTP from a non-localhost address, where browsers hide `navigator.locks`).
 *
 * Without a cross-tab lock two tabs could refresh at the same moment, and the backend's
 * refresh-reuse detection would revoke the session. Instead of risking that, only one tab is
 * "active" (allowed to refresh); other tabs show "Nexus is open in another tab" and can take
 * over, which deactivates the previous tab.
 *
 * Protocol over BroadcastChannel (no secrets): a new tab posts `hello {startedAt}` and listens for
 * PROBE_MS. An active tab answers `here`. Two tabs probing at once break the tie by start time,
 * then tab id: the newer one yields. `takeover` makes every other tab inactive.
 */
import type { SessionChannel } from "./channel";

export const PROBE_MS = 300;

export type GuardState = "probing" | "active" | "blocked";

export class TabGuard {
  #state: GuardState = "probing";
  #listeners = new Set<(state: GuardState) => void>();
  readonly #startedAt: number;
  readonly #tabId: string;
  readonly #channel: SessionChannel;
  #unsubscribe: (() => void) | null = null;

  constructor(channel: SessionChannel, tabId: string, now: number) {
    this.#channel = channel;
    this.#tabId = tabId;
    this.#startedAt = now;
  }

  get state(): GuardState {
    return this.#state;
  }

  get isActive(): boolean {
    return this.#state === "active";
  }

  /** Resolves with the state after probing. */
  start(probeMs: number = PROBE_MS): Promise<GuardState> {
    this.#unsubscribe = this.#channel.subscribe((message) => {
      if (message.type === "hello") {
        if (this.#state === "active") {
          this.#channel.post({ type: "here" });
        } else if (this.#state === "probing") {
          const theyAreOlder =
            message.startedAt < this.#startedAt ||
            (message.startedAt === this.#startedAt && message.from < this.#tabId);
          if (theyAreOlder) this.#set("blocked");
        }
      } else if (message.type === "here" && this.#state === "probing") {
        this.#set("blocked");
      } else if (message.type === "takeover") {
        this.#set("blocked");
      }
    });
    this.#channel.post({ type: "hello", startedAt: this.#startedAt });
    return new Promise((resolve) => {
      setTimeout(() => {
        if (this.#state === "probing") this.#set("active");
        resolve(this.#state);
      }, probeMs);
    });
  }

  takeOver(): void {
    this.#channel.post({ type: "takeover" });
    this.#set("active");
  }

  subscribe(listener: (state: GuardState) => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  stop(): void {
    this.#unsubscribe?.();
  }

  #set(state: GuardState): void {
    if (this.#state === state) return;
    this.#state = state;
    for (const listener of this.#listeners) listener(state);
  }
}
