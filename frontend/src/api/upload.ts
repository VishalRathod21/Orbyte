/**
 * Document upload: `POST /v1/documents?filename=<name>` with the raw file as the body (not
 * multipart) and `Content-Type: text/plain | text/markdown`.
 *
 * fetch() has no upload progress, so the transfer uses XMLHttpRequest. The session rules are the
 * same as the API client's (client.ts): bearer token from memory, one refresh and one retry on
 * 401 (a File can be sent again), and a response is dropped as "stale" if the session or
 * workspace changed while it was in flight.
 *
 * Progress here is FILE TRANSFER only. A 201 means "stored and queued"; processing happens later
 * and is tracked through the document's `ingestion.status`.
 */
import type { TokenStore } from "@/auth/tokenStore";
import type { DocumentContentType } from "@/lib/documentFiles";
import { ApiError, errorFromResponse } from "./errors";
import type { DocumentOut } from "./types";

export interface TransportRequest {
  url: string;
  headers: Record<string, string>;
  body: Blob;
  /** Bytes sent and total, as the browser reports them. */
  onProgress?: ((sent: number, total: number) => void) | undefined;
  signal?: AbortSignal | undefined;
}

export interface TransportResponse {
  status: number;
  body: string;
  header: (name: string) => string | null;
}

/** Sends one request; rejects with ApiError kind "network" or "aborted". */
export type UploadTransport = (request: TransportRequest) => Promise<TransportResponse>;

export const xhrTransport: UploadTransport = (request) =>
  new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", request.url);
    xhr.withCredentials = false; // same origin; the bearer token authenticates, not cookies
    for (const [name, value] of Object.entries(request.headers)) xhr.setRequestHeader(name, value);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) request.onProgress?.(event.loaded, event.total);
    };
    xhr.onload = () =>
      resolve({
        status: xhr.status,
        body: typeof xhr.responseText === "string" ? xhr.responseText : "",
        header: (name) => xhr.getResponseHeader(name),
      });
    xhr.onerror = () => reject(new ApiError({ kind: "network", title: "Network error" }));
    xhr.ontimeout = () => reject(new ApiError({ kind: "network", title: "Timed out" }));
    xhr.onabort = () => reject(new ApiError({ kind: "aborted", title: "Upload cancelled" }));
    if (request.signal) {
      if (request.signal.aborted) {
        reject(new ApiError({ kind: "aborted", title: "Upload cancelled" }));
        return;
      }
      request.signal.addEventListener("abort", () => xhr.abort(), { once: true });
    }
    xhr.send(request.body);
  });

export interface UploaderOptions {
  tokens: TokenStore;
  refresh: () => Promise<void>;
  onUnauthorized: () => void;
  transport?: UploadTransport;
}

export interface UploadInput {
  file: Blob;
  filename: string;
  contentType: DocumentContentType;
  onProgress?: (sent: number, total: number) => void;
  signal?: AbortSignal;
}

function toResponse(result: TransportResponse): Response {
  const headers = new Headers();
  for (const name of ["x-request-id", "retry-after", "content-type"]) {
    const value = result.header(name);
    if (value) headers.set(name, value);
  }
  // Response refuses a body for 204/304; errors always have one or none.
  return new Response(result.body || null, { status: result.status, headers });
}

export class DocumentUploader {
  readonly #options: UploaderOptions;
  readonly #transport: UploadTransport;

  constructor(options: UploaderOptions) {
    this.#options = options;
    this.#transport = options.transport ?? xhrTransport;
  }

  async upload(input: UploadInput): Promise<DocumentOut> {
    const { tokens } = this.#options;
    const epoch = tokens.epoch;
    const stale = () => new ApiError({ kind: "stale", title: "Session changed" });
    const ended = () =>
      new ApiError({ kind: "session-ended", status: 401, title: "Session ended" });
    const url = `/v1/documents?filename=${encodeURIComponent(input.filename)}`;
    const send = (token: string) =>
      this.#transport({
        url,
        headers: {
          Accept: "application/json",
          Authorization: `Bearer ${token}`,
          "Content-Type": input.contentType,
        },
        body: input.file,
        onProgress: input.onProgress,
        signal: input.signal,
      });

    let token = tokens.get()?.accessToken;
    if (!token) throw ended();
    let result = await send(token);
    if (result.status === 401) {
      if (tokens.epoch !== epoch) throw stale();
      if (tokens.get()?.accessToken === token) await this.#options.refresh();
      if (tokens.epoch !== epoch) throw stale();
      token = tokens.get()?.accessToken;
      if (!token) throw ended();
      result = await send(token);
      if (result.status === 401) {
        if (tokens.epoch !== epoch) throw stale();
        this.#options.onUnauthorized();
        throw ended();
      }
    }
    if (tokens.epoch !== epoch) throw stale();
    if (result.status < 200 || result.status >= 300)
      throw await errorFromResponse(toResponse(result));
    try {
      return JSON.parse(result.body) as DocumentOut;
    } catch {
      throw new ApiError({ kind: "http", status: result.status, title: "Invalid response" });
    }
  }
}
