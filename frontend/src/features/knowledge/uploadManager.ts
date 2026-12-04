/**
 * The upload queue of one workspace session: client-side checks, at most two transfers at a time,
 * per-file progress, cancellation, and a retry that cannot create duplicates.
 *
 * Framework-free (React reads it through useSyncExternalStore) so it can be tested directly.
 * It never reads file contents except to send them, and, for the duplicate check on retry, to
 * hash them in memory; nothing is logged or stored.
 */
import type { ApiClient } from "@/api/client";
import { isApiError } from "@/api/errors";
import type { DocumentOut, DocumentPageOut } from "@/api/types";
import type { DocumentUploader } from "@/api/upload";
import { checkFile, type DocumentContentType } from "@/lib/documentFiles";

export type UploadState =
  | "rejected" // failed a client-side check; never sent
  | "queued"
  | "uploading"
  | "checking" // retry: asking the server whether the earlier attempt was stored
  | "uploaded" // stored; processing continues on the server
  | "failed"
  | "cancelled";

export interface UploadItem {
  id: number;
  name: string;
  size: number;
  state: UploadState;
  /** File-transfer progress, 0–1. Not processing progress. */
  progress: number;
  message: string | null;
  retryable: boolean;
  document: DocumentOut | null;
}

interface Entry extends UploadItem {
  file: File;
  contentType: DocumentContentType | null;
  controller: AbortController | null;
  /** The server may have stored the file although no success response arrived. */
  ambiguous: boolean;
  startedAt: number;
}

export interface UploadManagerOptions {
  uploader: DocumentUploader;
  api: ApiClient;
  onUploaded: (document: DocumentOut) => void;
  concurrency?: number;
  now?: () => number;
  /** SHA-256 hex of a file, or null when it can't be computed. Tests inject a stand-in. */
  hash?: (file: Blob) => Promise<string | null>;
}

const ACTIVE: ReadonlySet<UploadState> = new Set(["queued", "uploading", "checking"]);

function failureCopy(error: unknown): { message: string; retryable: boolean; ambiguous: boolean } {
  if (!isApiError(error)) return { message: "Upload failed.", retryable: true, ambiguous: true };
  if (error.kind === "network") {
    return { message: "Connection lost. Retry to continue.", retryable: true, ambiguous: true };
  }
  if (error.kind === "session-ended") {
    return {
      message: "Your session ended. Sign in and upload again.",
      retryable: false,
      ambiguous: false,
    };
  }
  const fixed: Record<string, string> = {
    document_too_large: "Too large (max 10 MB).",
    unsupported_content_type: "Unsupported type.",
    invalid_content: "Not readable text (UTF-8 required).",
    empty_document: "Empty file.",
    invalid_filename: "Invalid file name.",
  };
  if (error.code && fixed[error.code]) {
    return { message: fixed[error.code] ?? "", retryable: false, ambiguous: false };
  }
  if (error.code === "storage_unavailable") {
    return { message: "Storage unavailable. Retry shortly.", retryable: true, ambiguous: false };
  }
  if (error.status === 403) {
    return { message: "You don't have permission to upload.", retryable: false, ambiguous: false };
  }
  if (error.status === 429) {
    return { message: "Too many requests. Retry shortly.", retryable: true, ambiguous: false };
  }
  if (error.status >= 500) {
    return {
      message: "Orbyte had a problem. Retry to continue.",
      retryable: true,
      ambiguous: true,
    };
  }
  return { message: "Upload failed.", retryable: false, ambiguous: false };
}

async function sha256Hex(file: Blob): Promise<string | null> {
  if (typeof crypto === "undefined" || !crypto.subtle) return null; // non-secure context
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

export class UploadManager {
  readonly #options: UploadManagerOptions;
  readonly #concurrency: number;
  readonly #now: () => number;
  #entries: Entry[] = [];
  #snapshot: readonly UploadItem[] = [];
  #listeners = new Set<() => void>();
  #nextId = 1;
  #running = 0;

  constructor(options: UploadManagerOptions) {
    this.#options = options;
    this.#concurrency = options.concurrency ?? 2;
    this.#now = options.now ?? Date.now;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  };

  getSnapshot = (): readonly UploadItem[] => this.#snapshot;

  get activeCount(): number {
    return this.#entries.filter((e) => ACTIVE.has(e.state)).length;
  }

  /** Queue files. A file already queued or in transfer is ignored (no double submission). */
  add(files: readonly File[]): void {
    for (const file of files) {
      const duplicate = this.#entries.some(
        (e) =>
          ACTIVE.has(e.state) &&
          e.file.name === file.name &&
          e.file.size === file.size &&
          e.file.lastModified === file.lastModified,
      );
      if (duplicate) continue;
      const check = checkFile(file);
      this.#entries.push({
        id: this.#nextId++,
        file,
        name: check.ok ? check.filename : file.name,
        size: file.size,
        contentType: check.ok ? check.contentType : null,
        state: check.ok ? "queued" : "rejected",
        progress: 0,
        message: check.ok ? null : check.message,
        retryable: false,
        document: null,
        controller: null,
        ambiguous: false,
        startedAt: 0,
      });
    }
    this.#publish();
    this.#pump();
  }

  /** Stop a queued or in-flight transfer. An upload the server already accepted stays. */
  cancel(id: number): void {
    const entry = this.#entries.find((e) => e.id === id);
    if (!entry || !ACTIVE.has(entry.state)) return;
    if (entry.controller) {
      entry.controller.abort(); // the transfer's own handler settles the entry
    } else {
      entry.state = "cancelled";
      entry.message = "Cancelled.";
      this.#publish();
    }
  }

  retry(id: number): void {
    const entry = this.#entries.find((e) => e.id === id);
    if (!entry || entry.state !== "failed" || !entry.retryable) return;
    entry.state = "queued";
    entry.message = null;
    entry.progress = 0;
    this.#publish();
    this.#pump();
  }

  /** Remove rows that are done (uploaded, rejected, failed, cancelled). */
  clearFinished(): void {
    this.#entries = this.#entries.filter((e) => ACTIVE.has(e.state));
    this.#publish();
  }

  /**
   * Abort every transfer and empty the queue (workspace change, sign-out, unmount). The manager
   * stays usable afterwards, which also keeps it correct under React StrictMode's remount.
   */
  abortAll(): void {
    const entries = this.#entries;
    this.#entries = [];
    for (const entry of entries) entry.controller?.abort();
    this.#publish();
  }

  #pump(): void {
    while (this.#running < this.#concurrency) {
      const next = this.#entries.find((e) => e.state === "queued");
      if (!next) return;
      this.#running += 1;
      void this.#run(next).finally(() => {
        this.#running -= 1;
        this.#pump();
      });
    }
  }

  async #run(entry: Entry): Promise<void> {
    const controller = new AbortController();
    entry.controller = controller;
    try {
      if (entry.ambiguous) {
        // An earlier attempt may have been stored. Ask before sending the file again.
        entry.state = "checking";
        entry.message = "Checking the earlier attempt…";
        this.#publish();
        const existing = await this.#findStored(entry, controller.signal);
        if (existing) return this.#succeed(entry, existing);
      }
      entry.state = "uploading";
      entry.message = null;
      entry.progress = 0;
      entry.startedAt ||= this.#now();
      this.#publish();
      const document = await this.#options.uploader.upload({
        file: entry.file,
        filename: entry.name,
        contentType: entry.contentType ?? "text/plain",
        signal: controller.signal,
        onProgress: (sent, total) => {
          entry.progress = total > 0 ? Math.min(1, sent / total) : 0;
          this.#publish();
        },
      });
      this.#succeed(entry, document);
    } catch (error) {
      if (!this.#entries.includes(entry)) return; // removed by abortAll
      if (isApiError(error) && (error.kind === "aborted" || error.kind === "stale")) {
        entry.state = "cancelled";
        entry.message = error.kind === "stale" ? "The workspace changed." : "Cancelled.";
        entry.retryable = false;
      } else {
        const failure = failureCopy(error);
        entry.state = "failed";
        entry.message = failure.message;
        entry.retryable = failure.retryable;
        entry.ambiguous = failure.ambiguous;
      }
      this.#publish();
    } finally {
      entry.controller = null;
    }
  }

  #succeed(entry: Entry, document: DocumentOut): void {
    if (!this.#entries.includes(entry)) return; // removed by abortAll
    entry.state = "uploaded";
    entry.progress = 1;
    entry.message = null;
    entry.document = document;
    entry.ambiguous = false;
    this.#publish();
    this.#options.onUploaded(document);
  }

  /** A document with this name and content, created since the first attempt started. */
  async #findStored(entry: Entry, signal: AbortSignal): Promise<DocumentOut | null> {
    const hash = await (this.#options.hash ?? sha256Hex)(entry.file);
    if (!hash) return null; // cannot verify: fall through to a normal upload
    const page = await this.#options.api.get<DocumentPageOut>("/v1/documents", {
      query: { limit: 50 },
      signal,
    });
    const since = entry.startedAt - 60_000;
    return (
      page.items.find(
        (d) =>
          d.filename === entry.name &&
          d.content_sha256 === hash &&
          new Date(d.created_at).getTime() >= since,
      ) ?? null
    );
  }

  #publish(): void {
    this.#snapshot = this.#entries.map(
      ({ id, name, size, state, progress, message, retryable, document }) => ({
        id,
        name,
        size,
        state,
        progress,
        message,
        retryable,
        document,
      }),
    );
    for (const listener of this.#listeners) listener();
  }
}
