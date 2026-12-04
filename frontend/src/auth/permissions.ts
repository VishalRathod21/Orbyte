/**
 * Permission names the frontend gates on. They mirror the seeded permissions (migration 0003, see
 * docs/product/api-contract.md). The UI gates on the `permissions[]` list from GET /v1/me, never on
 * role names, and the backend stays authoritative on every call.
 */
export type Permission =
  | "tenant:read"
  | "tenant:update"
  | "members:read"
  | "members:manage"
  | "roles:read"
  | "documents:read"
  | "documents:write"
  | "chat:use"
  | "gateway:use"
  | "apikeys:manage"
  | "audit:read"
  | "billing:read"
  | "tenant:transfer_ownership"
  // Agents, approvals, tools, evaluations and observability (backend core/security/permissions.py).
  | "agents:read"
  | "agents:run"
  | "agents:manage"
  | "approvals:decide"
  | "tools:manage"
  | "gateway:configure"
  | "evals:read"
  | "evals:write"
  | "observability:read";

export function hasPermission(
  permissions: readonly string[] | undefined,
  permission: Permission,
): boolean {
  return permissions?.includes(permission) ?? false;
}
