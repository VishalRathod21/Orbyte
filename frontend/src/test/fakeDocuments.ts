/**
 * In-memory model of the documents and audit endpoints, following the backend's rules
 * (backend/src/nexus/modules/documents): workspace isolation (another workspace's id is 404),
 * permission checks, newest-first cursor pages, the trust filter, the trust state machine
 * (TRUST_DECISIONS), retry and re-index eligibility, soft delete, and the stable error codes.
 */
import type { AuditEntryOut, DocumentOut, IngestionStatus, TrustLevel } from "@/api/types";
import type { TransportRequest, TransportResponse } from "@/api/upload";
import { ApiError } from "@/api/errors";

interface Stored {
  tenantId: string;
  deleted: boolean;
  doc: DocumentOut;
}

export interface Caller {
  tenantId: string;
  userId: string;
  permissions: readonly string[];
}

export interface Reply {
  status: number;
  body?: unknown;
}

const MAX_BYTES = 10 * 1024 * 1024;
const STALE_MS = 15 * 60_000;

function problem(status: number, code?: string): Reply {
  return { status, body: { type: "about:blank", title: "Error", status, detail: "Error", code } };
}

export class FakeDocuments {
  #store: Stored[] = [];
  #counter = 0;
  audit: Array<AuditEntryOut & { tenantId: string }> = [];
  /** Index state reported by GET …/index-status, per document id (default: complete). */
  indexState: Record<string, string> = {};
  /** When false, POST …/reindex answers `queued: false` (the broker refused). */
  brokerUp = true;
  /** Scripted outcomes for the next uploads: a status code, "network", or "stored-then-lost". */
  uploadScript: Array<number | "network" | "stored-then-lost" | "hang"> = [];
  /** Uploads received (after scripting), for assertions. */
  uploads: Array<{ filename: string; contentType: string; size: number }> = [];
  /** Hash the fake assigns to uploaded content (tests inject the same function client-side). */
  hashOf = (filename: string, size: number) => `sha-${filename}-${size}`;
  /** Bulk re-index page size override (to force several pages). */
  bulkPageSize = 500;

  #id(): string {
    this.#counter += 1;
    return `d0000000-0000-4000-8000-${this.#counter.toString().padStart(12, "0")}`;
  }

  /** Create a document directly (as if uploaded earlier). Newest documents list first. */
  seed(
    tenantId: string,
    options: {
      filename?: string;
      status?: IngestionStatus;
      trust?: TrustLevel | null;
      findings?: number;
      size?: number;
      createdBy?: string;
      createdByType?: "user" | "api_key";
      errorCode?: string;
      updatedAt?: string;
      createdAt?: string;
    } = {},
  ): DocumentOut {
    const id = this.#id();
    const now = new Date().toISOString();
    const status = options.status ?? "ready";
    const filename = options.filename ?? `doc-${this.#counter}.md`;
    const size = options.size ?? 2048;
    const trust =
      options.trust === undefined ? (status === "ready" ? "clean" : null) : options.trust;
    const doc: DocumentOut = {
      id,
      filename,
      content_type: filename.endsWith(".txt") ? "text/plain" : "text/markdown",
      size_bytes: size,
      content_sha256: this.hashOf(filename, size),
      created_by_type: options.createdByType ?? "user",
      created_by: options.createdBy ?? "99999999-0000-4000-8000-000000000009",
      created_at: options.createdAt ?? now,
      ingestion: {
        status,
        attempts: status === "pending" ? 0 : 1,
        chunk_count: status === "ready" ? 3 : null,
        error_code: status === "failed" ? (options.errorCode ?? "embedding_failed") : null,
        updated_at: options.updatedAt ?? now,
      },
      trust: trust
        ? {
            level: trust,
            screening_version: "screen-v1",
            screened_by: "ingestion",
            instruction_findings: options.findings ?? (trust === "clean" ? 0 : 2),
            flagged_chunks: trust === "clean" ? 0 : 1,
            superseded: false,
            screened_at: now,
            reviewed_at: trust === "approved" || trust === "quarantined" ? now : null,
            review_required: false,
          }
        : null,
    };
    this.#store.unshift({ tenantId, deleted: false, doc });
    return doc;
  }

  /** Move a document's ingestion forward, as the worker would. */
  advance(
    id: string,
    status: IngestionStatus,
    options: { trust?: TrustLevel; errorCode?: string } = {},
  ): void {
    const entry = this.#store.find((s) => s.doc.id === id);
    if (!entry?.doc.ingestion) return;
    const now = new Date().toISOString();
    entry.doc = {
      ...entry.doc,
      ingestion: {
        ...entry.doc.ingestion,
        status,
        attempts: Math.max(1, entry.doc.ingestion.attempts),
        chunk_count: status === "ready" ? 3 : null,
        error_code: status === "failed" ? (options.errorCode ?? "embedding_failed") : null,
        updated_at: now,
      },
      trust:
        status === "ready"
          ? {
              level: options.trust ?? "clean",
              screening_version: "screen-v1",
              screened_by: "ingestion",
              instruction_findings: options.trust === "flagged" ? 2 : 0,
              flagged_chunks: options.trust === "flagged" ? 1 : 0,
              superseded: false,
              screened_at: now,
              reviewed_at: null,
              review_required: false,
            }
          : entry.doc.trust,
    };
  }

  /** A workspace's documents that are not deleted, newest first. */
  visible(tenantId: string): DocumentOut[] {
    return this.#store.filter((s) => s.tenantId === tenantId && !s.deleted).map((s) => s.doc);
  }

  get(id: string): DocumentOut | undefined {
    return this.#store.find((s) => s.doc.id === id && !s.deleted)?.doc;
  }

  /** Append an audit entry (newest first), as the backend does for every change. */
  record(
    caller: { tenantId: string; userId: string },
    action: string,
    resourceType: string,
    resourceId: string,
    details: Record<string, unknown> = {},
    outcome = "success",
  ): void {
    this.audit.unshift({
      tenantId: caller.tenantId,
      id: `a-${this.audit.length + 1}`,
      created_at: new Date().toISOString(),
      actor_type: "user",
      actor_id: caller.userId,
      session_id: null,
      action,
      resource_type: resourceType,
      resource_id: resourceId,
      outcome,
      request_id: `req-audit-${this.audit.length + 1}`,
      ip: "127.0.0.1",
      user_agent: "vitest",
      details: details as AuditEntryOut["details"],
    });
  }

  #record(
    caller: Caller,
    action: string,
    resourceId: string,
    details: Record<string, unknown> = {},
  ) {
    this.record(caller, action, "document", resourceId, details);
  }

  #find(caller: Caller, id: string): Stored | undefined {
    // Another workspace's document is indistinguishable from a missing one.
    return this.#store.find((s) => s.doc.id === id && s.tenantId === caller.tenantId && !s.deleted);
  }

  /** Returns null when the path is not a documents or audit route. */
  handle(
    method: string,
    pathname: string,
    query: URLSearchParams,
    body: Record<string, unknown>,
    caller: Caller,
  ): Reply | null {
    const has = (permission: string) => caller.permissions.includes(permission);

    if (pathname === "/v1/audit-log" && method === "GET") {
      if (!has("audit:read")) return problem(403);
      const limit = Number(query.get("limit") ?? 50);
      const start = Number(query.get("cursor") ?? 0);
      const from = query.get("from");
      const to = query.get("to");
      const all = this.audit
        .filter((a) => a.tenantId === caller.tenantId)
        .filter((a) => !query.get("action") || a.action === query.get("action"))
        .filter((a) => !query.get("outcome") || a.outcome === query.get("outcome"))
        .filter(
          (a) => !query.get("resource_type") || a.resource_type === query.get("resource_type"),
        )
        .filter((a) => !from || a.created_at >= from)
        .filter((a) => !to || a.created_at <= to)
        .map(({ tenantId: _t, ...entry }) => entry);
      return {
        status: 200,
        body: {
          items: all.slice(start, start + limit),
          next_cursor: start + limit < all.length ? String(start + limit) : null,
        },
      };
    }
    if (!pathname.startsWith("/v1/documents")) return null;

    if (pathname === "/v1/documents" && method === "GET") {
      if (!has("documents:read")) return problem(403);
      const trust = query.get("trust");
      const limit = Number(query.get("limit") ?? 50);
      const start = Number(query.get("cursor") ?? 0);
      const all = this.#store
        .filter((s) => s.tenantId === caller.tenantId && !s.deleted)
        .map((s) => s.doc)
        .filter((d) =>
          trust === null ? true : trust === "unscreened" ? !d.trust : d.trust?.level === trust,
        );
      const items = all.slice(start, start + limit);
      const next = start + limit < all.length ? String(start + limit) : null;
      return { status: 200, body: { items, next_cursor: next } };
    }

    if (pathname === "/v1/documents/reindex" && method === "POST") {
      if (!has("tenant:update")) return problem(403);
      const ready = this.#store
        .filter(
          (s) =>
            s.tenantId === caller.tenantId && !s.deleted && s.doc.ingestion?.status === "ready",
        )
        .map((s) => s.doc)
        .sort((a, b) => a.id.localeCompare(b.id));
      const after = typeof body.after === "string" ? body.after : null;
      const rest = after ? ready.filter((d) => d.id > after) : ready;
      const page = rest.slice(0, Math.min(Number(body.limit ?? 200), this.bulkPageSize));
      const complete = page.filter((d) => (this.indexState[d.id] ?? "complete") === "complete");
      const onlyIncomplete = body.only_incomplete !== false;
      const queued = onlyIncomplete ? page.length - complete.length : page.length;
      return {
        status: 202,
        body: {
          considered: page.length,
          queued: this.brokerUp ? queued : 0,
          already_complete: onlyIncomplete ? complete.length : 0,
          unknown: 0,
          publish_failed: this.brokerUp ? 0 : queued,
          next_after: rest.length > page.length ? (page.at(-1)?.id ?? null) : null,
        },
      };
    }

    const match = /^\/v1\/documents\/([^/]+)(?:\/(ingestion|trust|reindex|index-status))?$/.exec(
      pathname,
    );
    if (!match) return problem(404, "document_not_found");
    const [, id = "", action] = match;
    if (!/^[0-9a-f-]{36}$/.test(id)) return problem(422);

    if (!action && method === "GET") {
      if (!has("documents:read")) return problem(403);
      const entry = this.#find(caller, id);
      return entry ? { status: 200, body: entry.doc } : problem(404, "document_not_found");
    }
    if (!action && method === "DELETE") {
      if (!has("documents:write")) return problem(403);
      const entry = this.#find(caller, id);
      if (!entry) return problem(404, "document_not_found");
      entry.deleted = true;
      this.#record(caller, "document.deleted", id);
      return { status: 204 };
    }
    if (action === "index-status" && method === "GET") {
      if (!has("documents:read")) return problem(403);
      const entry = this.#find(caller, id);
      if (!entry) return problem(404, "document_not_found");
      const ready = entry.doc.ingestion?.status === "ready";
      const state = ready ? (this.indexState[id] ?? "complete") : "not_indexed";
      const chunks = entry.doc.ingestion?.chunk_count ?? null;
      return {
        status: 200,
        body: {
          document_id: id,
          ingestion_status: entry.doc.ingestion?.status ?? null,
          chunk_count: chunks,
          indexed_points: state === "complete" ? chunks : state === "partial" ? 1 : 0,
          state,
          embedding_model: "fake-hash-v1",
        },
      };
    }
    if (action === "ingestion" && method === "POST") {
      if (!has("documents:write")) return problem(403);
      const entry = this.#find(caller, id);
      if (!entry) return problem(404, "document_not_found");
      const ingestion = entry.doc.ingestion;
      const stale =
        ingestion?.status === "processing" &&
        Date.now() - new Date(ingestion.updated_at).getTime() > STALE_MS;
      if (
        !ingestion ||
        !(ingestion.status === "failed" || ingestion.status === "pending" || stale)
      ) {
        return problem(409, "ingestion_not_retryable");
      }
      entry.doc = {
        ...entry.doc,
        ingestion: {
          ...ingestion,
          status: "pending",
          error_code: null,
          updated_at: new Date().toISOString(),
        },
      };
      this.#record(caller, "document.ingestion_requested", id);
      return { status: 202, body: entry.doc };
    }
    if (action === "reindex" && method === "POST") {
      if (!has("documents:write")) return problem(403);
      const entry = this.#find(caller, id);
      if (!entry) return problem(404, "document_not_found");
      if (entry.doc.ingestion?.status !== "ready") return problem(409, "reindex_not_allowed");
      if (this.brokerUp) {
        this.indexState[id] = "complete";
        this.#record(caller, "document.reindex_requested", id);
      }
      return { status: 202, body: { document_id: id, queued: this.brokerUp } };
    }
    if (action === "trust" && method === "POST") {
      if (!has("tenant:update")) return problem(403);
      const entry = this.#find(caller, id);
      if (!entry) return problem(404, "document_not_found");
      const current = entry.doc.trust;
      if (!current) return problem(409, "document_not_screened");
      const rules: Record<string, [TrustLevel, TrustLevel[]]> = {
        approve: ["approved", ["flagged", "quarantined"]],
        quarantine: ["quarantined", ["clean", "flagged", "approved"]],
      };
      const rule = rules[String(body.decision)];
      if (!rule) return problem(422);
      if (!rule[1].includes(current.level)) return problem(409, "trust_transition_not_allowed");
      // Trust matrix T18 (backend migration 0018): only an owner releases a quarantined document.
      // The fake has no role names; owners are the only callers holding ownership transfer.
      if (
        current.level === "quarantined" &&
        rule[0] === "approved" &&
        !has("tenant:transfer_ownership")
      ) {
        return problem(403, "owner_approval_required");
      }
      entry.doc = {
        ...entry.doc,
        trust: { ...current, level: rule[0], reviewed_at: new Date().toISOString() },
      };
      this.#record(caller, "document.trust_changed", id, { previous: current.level, new: rule[0] });
      return { status: 200, body: entry.doc };
    }
    return problem(405);
  }

  /** The upload endpoint, as an UploadTransport body (see FakeBackend.uploadTransport). */
  async upload(
    request: TransportRequest,
    caller: Caller | null,
    latencyMs: number,
  ): Promise<TransportResponse> {
    const reply = (r: Reply): TransportResponse => ({
      status: r.status,
      body: r.body === undefined ? "" : JSON.stringify(r.body),
      header: (name) => (name.toLowerCase() === "x-request-id" ? "req-upload" : null),
    });
    const wait = (ms: number) =>
      new Promise<void>((resolve, reject) => {
        const timer = setTimeout(resolve, ms);
        request.signal?.addEventListener("abort", () => {
          clearTimeout(timer);
          reject(new ApiError({ kind: "aborted", title: "Upload cancelled" }));
        });
      });
    const size = request.body.size;
    const scripted = this.uploadScript.shift();
    if (scripted === "hang") {
      request.onProgress?.(Math.floor(size / 2), size);
      await wait(60 * 60_000);
    }
    request.onProgress?.(Math.floor(size / 2), size);
    await wait(latencyMs);
    request.onProgress?.(size, size);
    await wait(latencyMs);
    if (scripted === "network") throw new ApiError({ kind: "network", title: "Network error" });
    if (typeof scripted === "number") {
      const codes: Record<number, string> = {
        413: "document_too_large",
        415: "unsupported_content_type",
        503: "storage_unavailable",
      };
      return reply(
        problem(scripted, codes[scripted] ?? (scripted === 422 ? "invalid_content" : undefined)),
      );
    }
    if (!caller) return reply(problem(401));
    if (!caller.permissions.includes("documents:write")) return reply(problem(403));
    const filename = new URL(request.url, "http://x").searchParams.get("filename") ?? "";
    const contentType = request.headers["Content-Type"] ?? "";
    if (!["text/plain", "text/markdown"].includes(contentType))
      return reply(problem(415, "unsupported_content_type"));
    if (size > MAX_BYTES) return reply(problem(413, "document_too_large"));
    if (size === 0) return reply(problem(422, "empty_document"));
    this.uploads.push({ filename, contentType, size });
    const doc = this.seed(caller.tenantId, {
      filename,
      size,
      status: "pending",
      createdBy: caller.userId,
    });
    this.#record(caller, "document.uploaded", doc.id);
    if (scripted === "stored-then-lost")
      throw new ApiError({ kind: "network", title: "Network error" });
    return reply({ status: 201, body: doc });
  }
}
