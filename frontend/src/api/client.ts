/**
 * The typed, same-origin API client. UI code never calls fetch directly.
 *
 * - Sends `Authorization: Bearer` from the in-memory token store; never an API key.
 * - 401 on a normal endpoint: refresh once (single flight, cross-tab lock), then retry once.
 *   A second 401 ends the session. Auth endpoints are handled by the coordinator instead.
 * - Workspace isolation: a request remembers the token-store epoch it started under. If the
 *   session or workspace changes before the response arrives (switch, sign-in, sign-out in any
 *   tab), the response is dropped with a "stale" error, so data from one workspace can never be
 *   delivered to a cache entry or screen of another. This is also why a 401 is not retried when
 *   the refresh lands in a different session.
 * - Errors are normalized to ApiError (errors.ts).
 */
import type { TokenStore } from "@/auth/tokenStore";
import { ApiError, errorFromResponse } from "./errors";

export type QueryValue = string | number | boolean | null | undefined;

export interface RequestOptions {
  query?: Record<string, QueryValue>;
  body?: unknown;
  signal?: AbortSignal;
  /**
   * Treat 401 as an ordinary error instead of an expired session. Only for endpoints where 401
   * is a business answer: `POST /v1/me/password` answers 401 for a wrong current password, and
   * refreshing and signing the user out for a typo would be wrong.
   */
  unauthorizedIsError?: boolean;
  /**
   * Extra request headers. Only names in EXTRA_HEADERS are sent; the client's own headers
   * (Accept, Authorization, Content-Type) can't be overridden.
   */
  headers?: Record<string, string>;
}

/** The request headers a caller may add (`POST /v1/agents/{id}/runs` takes Idempotency-Key). */
export const EXTRA_HEADERS: readonly string[] = ["idempotency-key"];

export interface ApiClientOptions {
  fetch: typeof fetch;
  tokens: TokenStore;
  /** Single-flight, cross-tab refresh (SessionCoordinator.refresh). */
  refresh: () => Promise<void>;
  /** Called when a freshly refreshed token is still rejected. */
  onUnauthorized: () => void;
}

export function buildUrl(path: string, query?: Record<string, QueryValue>): string {
  if (!path.startsWith("/")) throw new Error(`API paths are same-origin and absolute: ${path}`);
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null) params.append(key, String(value));
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

/** One Server-Sent Events block (`event:` and `data:` lines); null for comments or junk. */
export function parseEvent(block: string): { name: string; data: unknown } | null {
  let name = "message";
  const data: string[] = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) name = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
  }
  if (data.length === 0) return null;
  try {
    return { name, data: JSON.parse(data.join("\n")) as unknown };
  } catch {
    return null;
  }
}

function staleError(): ApiError {
  return new ApiError({ kind: "stale", title: "Session changed" });
}

export class ApiClient {
  readonly #options: ApiClientOptions;

  constructor(options: ApiClientOptions) {
    this.#options = options;
  }

  get<T>(path: string, options: Omit<RequestOptions, "body"> = {}): Promise<T> {
    return this.request<T>("GET", path, options);
  }

  post<T>(path: string, body?: unknown, options: Omit<RequestOptions, "body"> = {}): Promise<T> {
    return this.request<T>("POST", path, { ...options, body });
  }

  patch<T>(path: string, body?: unknown, options: Omit<RequestOptions, "body"> = {}): Promise<T> {
    return this.request<T>("PATCH", path, { ...options, body });
  }

  delete<T = void>(path: string, options: Omit<RequestOptions, "body"> = {}): Promise<T> {
    return this.request<T>("DELETE", path, options);
  }

  async request<T>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
    const { tokens } = this.#options;
    const epoch = tokens.epoch;
    const url = buildUrl(path, options.query);
    let usedToken = tokens.get()?.accessToken;
    let response = await this.#send(method, url, usedToken, options);

    if (response.status === 401 && !options.unauthorizedIsError) {
      if (tokens.epoch !== epoch) throw staleError();
      // Another caller may already have refreshed while this request was in flight.
      if (!tokens.get() || tokens.get()?.accessToken === usedToken) {
        await this.#options.refresh();
      }
      if (tokens.epoch !== epoch) throw staleError(); // the refresh landed in another session
      usedToken = tokens.get()?.accessToken;
      if (!usedToken)
        throw new ApiError({ kind: "session-ended", status: 401, title: "Session ended" });
      response = await this.#send(method, url, usedToken, options);
      if (response.status === 401) {
        if (tokens.epoch !== epoch) throw staleError();
        this.#options.onUnauthorized();
        throw new ApiError({ kind: "session-ended", status: 401, title: "Session ended" });
      }
    }

    if (tokens.epoch !== epoch) throw staleError();
    if (!response.ok) throw await errorFromResponse(response);
    if (response.status === 204 || response.headers.get("content-length") === "0") {
      return undefined as T;
    }
    try {
      const data = (await response.json()) as T;
      if (tokens.epoch !== epoch) throw staleError();
      return data;
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError({
        kind: "http",
        status: response.status,
        title: "Invalid response",
      });
    }
  }

  /**
   * POST and read a Server-Sent Events answer (Phase 3, `text/event-stream`).
   *
   * Same session rules as `request`: one refresh on 401, and every event is dropped with a
   * "stale" error once the session or workspace has changed. `onEvent` receives each event's
   * name and parsed JSON data in order. An error response before the stream starts is thrown
   * as an ApiError, exactly like `request`. Aborting the signal closes the connection, which the
   * server records as a cancelled answer.
   */
  async stream(
    path: string,
    body: unknown,
    onEvent: (name: string, data: unknown, requestId: string | undefined) => void,
    options: Omit<RequestOptions, "body" | "query"> = {},
  ): Promise<void> {
    const { tokens } = this.#options;
    const epoch = tokens.epoch;
    const url = buildUrl(path);
    const send = (token: string | undefined) =>
      this.#send("POST", url, token, { ...options, body }, "text/event-stream");
    let usedToken = tokens.get()?.accessToken;
    let response = await send(usedToken);
    if (response.status === 401) {
      if (tokens.epoch !== epoch) throw staleError();
      if (!tokens.get() || tokens.get()?.accessToken === usedToken) await this.#options.refresh();
      if (tokens.epoch !== epoch) throw staleError();
      usedToken = tokens.get()?.accessToken;
      if (!usedToken)
        throw new ApiError({ kind: "session-ended", status: 401, title: "Session ended" });
      response = await send(usedToken);
      if (response.status === 401) {
        if (tokens.epoch !== epoch) throw staleError();
        this.#options.onUnauthorized();
        throw new ApiError({ kind: "session-ended", status: 401, title: "Session ended" });
      }
    }
    if (tokens.epoch !== epoch) throw staleError();
    if (!response.ok) throw await errorFromResponse(response);
    if (!response.body)
      throw new ApiError({ kind: "http", status: 502, title: "Invalid response" });
    const requestId = response.headers.get("x-request-id") ?? undefined;
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    try {
      for (;;) {
        let chunk: ReadableStreamReadResult<Uint8Array>;
        try {
          chunk = await reader.read();
        } catch {
          if (options.signal?.aborted)
            throw new ApiError({ kind: "aborted", title: "Request cancelled" });
          throw new ApiError({ kind: "network", title: "Network error" });
        }
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true }).replace(/\r\n/g, "\n");
        let end = buffer.indexOf("\n\n");
        while (end !== -1) {
          const block = buffer.slice(0, end);
          buffer = buffer.slice(end + 2);
          end = buffer.indexOf("\n\n");
          const event = parseEvent(block);
          if (!event) continue;
          if (tokens.epoch !== epoch) throw staleError();
          onEvent(event.name, event.data, requestId);
        }
      }
    } finally {
      reader.releaseLock();
    }
  }

  async #send(
    method: string,
    url: string,
    token: string | undefined,
    options: RequestOptions,
    accept = "application/json",
  ): Promise<Response> {
    const headers: Record<string, string> = {};
    for (const [name, value] of Object.entries(options.headers ?? {})) {
      if (EXTRA_HEADERS.includes(name.toLowerCase())) headers[name] = value;
    }
    headers.Accept = accept;
    if (token) headers.Authorization = `Bearer ${token}`;
    let body: string | undefined;
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.body);
    }
    try {
      return await this.#options.fetch(url, {
        method,
        headers,
        body,
        credentials: "same-origin",
        signal: options.signal,
      });
    } catch (error) {
      if (
        options.signal?.aborted ||
        (error instanceof DOMException && error.name === "AbortError")
      ) {
        throw new ApiError({ kind: "aborted", title: "Request cancelled" });
      }
      throw new ApiError({ kind: "network", title: "Network error" });
    }
  }
}
