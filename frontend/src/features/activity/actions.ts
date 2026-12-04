/**
 * Audit actions in plain words. The codes are the ones the backend records (identity, management
 * and documents modules). An action that isn't listed is shown by its code, never guessed.
 */
import type { AuditEntryOut } from "@/api/types";

export const ACTION_TEXT: Record<string, string> = {
  "document.uploaded": "uploaded a document",
  "document.deleted": "deleted a document",
  "document.trust_changed": "changed a document's review status",
  "document.ingestion_requested": "retried processing a document",
  "document.reindex_requested": "requested a re-index",
  "auth.login.succeeded": "signed in",
  "auth.login.failed": "had a failed sign-in",
  "auth.logout": "signed out",
  "auth.signup": "created the workspace",
  "auth.tenant_switched": "switched to this workspace",
  "auth.session.revoked": "had a session ended",
  "auth.refresh.reuse_detected": "had a session ended after a reused refresh token",
  "auth.refresh.failed": "had a failed session renewal",
  "auth.csrf_failed": "failed a request-forgery check",
  "auth.rate_limited": "was rate limited",
  "auth.password_changed": "changed their password",
  "auth.password_change.failed": "had a failed password change",
  "auth.password_reset_by_operator": "had their password reset by an operator",
  "auth.sessions_revoked_by_operator": "had sessions ended by an operator",
  "auth.permission_denied": "was denied an action",
  "invitation.created": "invited someone",
  "invitation.accepted": "accepted an invitation",
  "invitation.accept_failed": "had a failed invitation attempt",
  "invitation.revoked": "revoked an invitation",
  "member.role_changed": "changed a member's role",
  "member.removed": "removed a member",
  "api_key.created": "created an API key",
  "api_key.revoked": "revoked an API key",
  "tenant.updated": "updated workspace settings",
  "tenant.bootstrapped": "set up the workspace",
  "document.trust_rescreened": "re-screened a document",
  "document.trust_change_denied": "was refused a review change",
  "conversation.deleted": "deleted a conversation",
  "agent.created": "created an agent",
  "agent.updated": "updated an agent",
  "agent.run_started": "started an agent run",
  "agent.run_cancelled": "cancelled an agent run",
  "approval.approved": "approved a tool call",
  "approval.rejected": "rejected a tool call",
  "tool.registered": "registered a tool",
  "tool.updated": "updated a tool",
  "evaluation.dataset_created": "created an evaluation dataset",
  "evaluation.run_started": "started an evaluation run",
  "evaluation.run_cancelled": "cancelled an evaluation run",
};

/** Actions offered in the filter (the API matches the exact code). */
export const FILTER_ACTIONS = Object.keys(ACTION_TEXT).sort();

export const RESOURCE_TYPES = [
  "document",
  "session",
  "membership",
  "invitation",
  "api_key",
  "tenant",
  "user",
  "conversation",
  "agent",
  "agent_run",
  "approval",
  "tool",
];

export const OUTCOMES = ["success", "failure", "denied"] as const;

export interface PersonLike {
  email: string;
  full_name: string;
}

/** Who did it, from what the API returns: an actor type and (sometimes) an id. */
export function actorLabel(
  entry: Pick<AuditEntryOut, "actor_type" | "actor_id">,
  myId: string,
  directory?: ReadonlyMap<string, PersonLike>,
): string {
  if (entry.actor_id && entry.actor_id === myId) return "You";
  const known = entry.actor_id ? directory?.get(entry.actor_id) : undefined;
  if (known) return known.full_name || known.email;
  switch (entry.actor_type) {
    case "user":
      return "A member";
    case "api_key":
      return "An API key";
    case "system":
      return "Orbyte";
    case "operator":
      return "An operator";
    case "anonymous":
      return "Someone not signed in";
    default:
      return entry.actor_type;
  }
}

export function actionLabel(action: string): string {
  return ACTION_TEXT[action] ?? action;
}

const SENSITIVE_KEY = /token|secret|password|hash|credential|authorization|cookie/i;

/**
 * Detail values as display text. The backend records no secrets in audit details (key names,
 * counts, levels); as a second line of defence, any value under a secret-looking key is hidden.
 */
export function detailRows(details: AuditEntryOut["details"]): Array<[string, string]> {
  return Object.entries(details ?? {}).map(([key, value]) => [
    key,
    SENSITIVE_KEY.test(key)
      ? "hidden"
      : value === null
        ? "none"
        : typeof value === "object"
          ? JSON.stringify(value)
          : String(value),
  ]);
}
