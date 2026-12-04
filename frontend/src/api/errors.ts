/**
 * One error type for every API failure, and one place for user-facing copy.
 *
 * Backend shapes (docs/product/api-contract.md):
 * - RFC 9457 problem+json `{type, title, status, detail, code?}`. Gateway, RAG and documents errors
 *   carry a stable `code`; identity errors do not, so copy falls back to the HTTP status.
 * - 422 validation: problem+json `{detail: "Request validation failed", errors: [{loc, msg, type}]}`
 *   (backend nexus/api/errors.py). The OpenAPI document still advertises FastAPI's default
 *   `{detail: [...]}` (HTTPValidationError), so both shapes are accepted.
 * Server `detail` text is never shown by default: only copy from this file, plus the request id.
 */

export type ApiErrorKind =
  | "http" // the server answered with an error status
  | "network" // no response (offline, DNS, proxy down, timeout)
  | "aborted" // the caller cancelled (AbortController)
  | "stale" // the session or workspace changed while the request was in flight
  | "session-ended"; // the session cannot be renewed; the app is signing out

export interface ApiErrorInit {
  kind: ApiErrorKind;
  status?: number;
  code?: string | undefined;
  title?: string;
  detail?: string | undefined;
  requestId?: string | undefined;
  retryAfter?: number | undefined;
  fieldErrors?: Record<string, string> | undefined;
}

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number;
  readonly code: string | undefined;
  readonly title: string;
  /** Server detail. Not for display unless a caller has a reason (see policyDetail). */
  readonly detail: string | undefined;
  readonly requestId: string | undefined;
  readonly retryAfter: number | undefined;
  readonly fieldErrors: Record<string, string> | undefined;

  constructor(init: ApiErrorInit) {
    super(init.title ?? init.kind);
    this.name = "ApiError";
    this.kind = init.kind;
    this.status = init.status ?? 0;
    this.code = init.code;
    this.title = init.title ?? init.kind;
    this.detail = init.detail;
    this.requestId = init.requestId;
    this.retryAfter = init.retryAfter;
    this.fieldErrors = init.fieldErrors;
  }
}

export function isApiError(value: unknown): value is ApiError {
  return value instanceof ApiError;
}

/** Retry-After in seconds (delta form only; the backend never sends an HTTP date). */
export function parseRetryAfter(value: string | null): number | undefined {
  if (!value) return undefined;
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds >= 0 ? Math.ceil(seconds) : undefined;
}

function fieldName(loc: unknown[]): string {
  // loc is ["body", "email"] or ["query", "limit"]; nested paths join with dots.
  const parts = loc.slice(loc[0] === "body" || loc[0] === "query" ? 1 : 0);
  return parts.map(String).join(".") || "_";
}

/** Build an ApiError from a non-2xx response. Never throws. */
export async function errorFromResponse(response: Response): Promise<ApiError> {
  const requestId = response.headers.get("x-request-id") ?? undefined;
  const retryAfter = parseRetryAfter(response.headers.get("retry-after"));
  let body: unknown = undefined;
  try {
    const text = await response.text();
    body = text ? JSON.parse(text) : undefined;
  } catch {
    body = undefined; // non-JSON error page from a proxy: the status alone decides the copy
  }
  const obj = (typeof body === "object" && body !== null ? body : {}) as Record<string, unknown>;
  let fieldErrors: Record<string, string> | undefined;
  let detail: string | undefined;
  const items = Array.isArray(obj.errors)
    ? obj.errors
    : Array.isArray(obj.detail)
      ? obj.detail
      : null;
  if (items) {
    fieldErrors = {};
    for (const item of items as Array<Record<string, unknown>>) {
      const loc = Array.isArray(item.loc) ? (item.loc as unknown[]) : [];
      const name = fieldName(loc);
      if (!(name in fieldErrors) && typeof item.msg === "string") fieldErrors[name] = item.msg;
    }
  }
  if (typeof obj.detail === "string") detail = obj.detail;
  return new ApiError({
    kind: "http",
    status: response.status,
    code: typeof obj.code === "string" ? obj.code : undefined,
    title: typeof obj.title === "string" ? obj.title : response.statusText || "Error",
    detail,
    requestId,
    retryAfter,
    fieldErrors,
  });
}

/** Copy keyed by backend `code` (gateway, RAG and documents). Extended per feature milestone. */
const CODE_MESSAGES: Record<string, string> = {
  quality_models_not_enabled: "The Quality model isn't enabled for this workspace.",
  quality_concurrency_limited: "A Quality answer is already running in this workspace.",
  quality_quota_exceeded: "This workspace has used today's Quality answers.",
  quality_limiter_unavailable: "The Quality model is temporarily unavailable.",
  gateway_saturated: "Orbyte is busy right now. Try again shortly.",
  provider_timeout: "The model took too long to answer.",
  provider_unreachable: "The model is unreachable right now.",
  provider_error: "The model returned an error.",
  model_not_found: "That model isn't available.",
  document_not_found: "That document doesn't exist or was deleted.",
  document_too_large: "The file is larger than 10 MB.",
  unsupported_content_type: "Only .txt, .md and .markdown files are supported.",
  invalid_filename: "The file name isn't allowed, or doesn't match its type.",
  empty_document: "The file is empty.",
  invalid_content: "The file isn't readable UTF-8 text.",
  storage_unavailable: "Document storage is unavailable right now. Try again shortly.",
  ingestion_not_retryable: "Processing can't be retried for this document right now.",
  reindex_not_allowed: "Only documents that finished processing can be re-indexed.",
  trust_transition_not_allowed: "This document's review status changed. The list was refreshed.",
  owner_approval_required: "Only a workspace owner can approve a quarantined document.",
  document_not_screened: "This document hasn't been screened yet. Re-index it to screen it.",
  invalid_cursor: "This list is out of date. Reload it.",
};

export type ErrorContext = "default" | "login" | "signup" | "invite";

/** User-facing copy for any error. `context` adjusts identity errors that have no code. */
export function errorMessage(error: unknown, context: ErrorContext = "default"): string {
  if (!isApiError(error)) return "Something went wrong. Try again.";
  switch (error.kind) {
    case "network":
      return "Can't reach Orbyte. Check your connection.";
    case "aborted":
      return "The request was cancelled.";
    case "stale":
      return "The workspace changed. Reloading its data.";
    case "session-ended":
      return "Your session ended. Sign in again to continue.";
    case "http":
      break;
  }
  const byCode = error.code ? CODE_MESSAGES[error.code] : undefined;
  if (byCode) return byCode;
  const s = error.status;
  const auth = context !== "default";
  if (s === 400 && context === "invite") {
    return "This invitation is invalid or has expired. Ask for a new one.";
  }
  if (s === 401 && context === "login") return "Email or password is incorrect.";
  if (s === 401 && context === "invite") return "The password is incorrect for this account.";
  if (s === 401) return "Your session ended. Sign in again to continue.";
  if (s === 403 && context === "login") return "You don't have access to that workspace.";
  if (s === 403) return "You don't have access to this.";
  if (s === 404 && context === "signup") {
    return "Registration is closed. Ask an administrator for an invitation.";
  }
  if (s === 404) return "Not found.";
  if (s === 409 && context === "signup") return "That workspace URL or email is already in use.";
  if (s === 409) return "This changed since it was loaded. Refresh and try again.";
  if (s === 422) return "Some fields need attention.";
  if (s === 429) {
    return error.retryAfter
      ? `Too many attempts. Try again in ${error.retryAfter} seconds.`
      : "Too many attempts. Try again later.";
  }
  if (s === 503 && auth) return "Sign-in is temporarily unavailable.";
  if (s >= 500) return "Orbyte is having trouble right now. Try again shortly.";
  return "Something went wrong. Try again.";
}

/**
 * The identity service's 422 policy messages are written for end users ("password must be at
 * least 12 characters", "This organization slug is reserved"); show them on auth forms only.
 */
export function policyDetail(error: unknown): string | undefined {
  if (!isApiError(error) || error.kind !== "http" || error.status !== 422) return undefined;
  if (error.fieldErrors) return undefined; // schema validation, not a policy message
  const d = error.detail;
  return d && d.length <= 200 ? d.charAt(0).toUpperCase() + d.slice(1) : undefined;
}
