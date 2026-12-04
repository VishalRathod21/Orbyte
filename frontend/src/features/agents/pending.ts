/**
 * Pending approvals, shared by the sidebar badge (initial chunk) and the Agents pages (lazy
 * chunk). Kept tiny on purpose: it must not pull the Agents feature into the initial download.
 */
import { useQuery } from "@tanstack/react-query";
import type { ApiClient } from "@/api/client";
import { keys } from "@/api/keys";
import type { ApprovalListOut } from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";

export const APPROVALS_POLL_MS = 10_000;

export function approvalsQuery(api: ApiClient, tenantId: string, status: "pending" | "all") {
  return {
    queryKey: keys.approvalList(tenantId, status),
    queryFn: ({ signal }: { signal?: AbortSignal }) =>
      api.get<ApprovalListOut>("/v1/approvals", {
        query: { status: status === "pending" ? "pending" : undefined },
        signal,
      }),
    refetchInterval: status === "pending" ? APPROVALS_POLL_MS : (false as const),
  };
}

/** Requests still open (the API lists `pending` rows; an expired one can't be decided). */
export function usePendingApprovalCount(): number {
  const api = useApi();
  const { me, can } = useCurrentSession();
  const query = useQuery({
    ...approvalsQuery(api, me.tenant.id, "pending"),
    enabled: can("approvals:decide"),
  });
  const now = Date.now();
  return (query.data?.items ?? []).filter((a) => Date.parse(a.expires_at) > now).length;
}
