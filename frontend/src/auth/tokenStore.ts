/**
 * The access token and CSRF token live here, in module memory only (ADR-0036). Nothing in this
 * file touches localStorage, sessionStorage, IndexedDB, cookies or the URL.
 *
 * `epoch` changes whenever the session identity changes (new session id: login, workspace switch,
 * another tab's switch) or the session is cleared. A plain refresh keeps the session id and the
 * epoch. The API client compares epochs before and after a request, so a response that started
 * under one workspace can never be delivered under another.
 */
import { readAccessClaims } from "./jwt";

export interface AccessGrant {
  accessToken: string;
  csrfToken: string;
  /** Epoch milliseconds when the access token expires (client clock). */
  expiresAt: number;
  /** Lifetime the server granted, in seconds. */
  expiresIn: number;
  tenantId: string;
  sessionId: string;
  userId: string;
}

type Listener = () => void;

export class TokenStore {
  #grant: AccessGrant | null = null;
  #epoch = 0;
  #listeners = new Set<Listener>();

  get(): AccessGrant | null {
    return this.#grant;
  }

  get epoch(): number {
    return this.#epoch;
  }

  /** Build a grant from a server response. Returns null for a token without routing claims. */
  static grantFrom(
    body: { access_token: string; csrf_token: string; expires_in: number },
    now: number,
  ): AccessGrant | null {
    const claims = readAccessClaims(body.access_token);
    if (!claims) return null;
    return {
      accessToken: body.access_token,
      csrfToken: body.csrf_token,
      expiresIn: body.expires_in,
      expiresAt: now + body.expires_in * 1000,
      tenantId: claims.tid,
      sessionId: claims.sid,
      userId: claims.sub,
    };
  }

  set(grant: AccessGrant): void {
    const previous = this.#grant;
    if (!previous || previous.sessionId !== grant.sessionId) this.#epoch += 1;
    this.#grant = grant;
    this.#emit();
  }

  clear(): void {
    if (this.#grant === null) return;
    this.#grant = null;
    this.#epoch += 1;
    this.#emit();
  }

  subscribe(listener: Listener): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  #emit(): void {
    for (const listener of this.#listeners) listener();
  }
}
