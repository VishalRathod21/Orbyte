/**
 * Agent data (ADR-0043..0047). Every key starts with ["t", tenantId].
 *
 * Live updates are POLLING, not a stream: a run's events are fetched with the `after` cursor
 * every few seconds while the run is active and never once it has finished. The backend can also
 * stream these events as text/event-stream; polling was chosen here because it needs no extra
 * client protocol and degrades the same way as the rest of the app.
 */
import {
  useInfiniteQuery,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import type { ApiClient } from "@/api/client";
import { keys } from "@/api/keys";
import type {
  AdminOverview,
  AgentListOut,
  AgentRunEvent,
  AgentRunEvents,
  AgentRunOut,
  AgentRunPage,
  ApprovalOut,
  ProviderList,
  ToolListOut,
  ToolServerListOut,
} from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import { approvalsQuery } from "./pending";
import { isActive } from "./presentation";

export const RUN_POLL_MS = 2500;
export const LIST_POLL_MS = 10_000;
const PAGE = 25;

function useTenantId(): string {
  return useCurrentSession().me.tenant.id;
}

// ----------------------------------------------------------------------------- runs

export function useAgentRuns(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useInfiniteQuery({
    queryKey: keys.agentRuns(tenantId),
    enabled,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.get<AgentRunPage>("/v1/agent-runs", {
        query: { limit: PAGE, cursor: pageParam },
        signal,
      }),
    getNextPageParam: (last) => last.next_cursor,
    // Keep the list fresh while anything on its first page is still active.
    refetchInterval: (query) =>
      query.state.data?.pages[0]?.items.some((r) => isActive(r.status)) ? LIST_POLL_MS : false,
  });
}

export interface RunTimeline {
  run: AgentRunOut;
  events: AgentRunEvent[];
}

/** Fetch events after the last one we hold and merge them (idempotent on `seq`). */
export async function fetchTimeline(
  api: ApiClient,
  previous: RunTimeline | undefined,
  runId: string,
  signal?: AbortSignal,
): Promise<RunTimeline> {
  const after = previous?.events.at(-1)?.seq ?? 0;
  const page = await api.get<AgentRunEvents>(`/v1/agent-runs/${runId}/events`, {
    query: { after, limit: 200 },
    signal,
  });
  const seen = new Set(previous?.events.map((e) => e.seq));
  const merged = [...(previous?.events ?? []), ...page.events.filter((e) => !seen.has(e.seq))];
  merged.sort((a, b) => a.seq - b.seq);
  return { run: page.run, events: merged };
}

export function useRunTimeline(runId: string) {
  const api = useApi();
  const tenantId = useTenantId();
  const client = useQueryClient();
  const key = keys.agentRunEvents(tenantId, runId);
  return useQuery({
    queryKey: key,
    queryFn: ({ signal }) =>
      fetchTimeline(api, client.getQueryData<RunTimeline>(key), runId, signal),
    refetchInterval: (query) =>
      query.state.data && isActive(query.state.data.run.status) ? RUN_POLL_MS : false,
    refetchIntervalInBackground: false,
  });
}

function invalidateAgents(client: QueryClient, tenantId: string) {
  void client.invalidateQueries({ queryKey: keys.agents(tenantId) });
  void client.invalidateQueries({ queryKey: keys.approvals(tenantId) });
  void client.invalidateQueries({ queryKey: keys.adminOverview(tenantId) });
}

export function useCancelRun(runId: string) {
  const api = useApi();
  const tenantId = useTenantId();
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<AgentRunOut>(`/v1/agent-runs/${runId}/cancel`),
    onSettled: () => invalidateAgents(client, tenantId),
  });
}

// ----------------------------------------------------------------------------- definitions

export function useAgents(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.agentList(tenantId),
    enabled,
    queryFn: ({ signal }) => api.get<AgentListOut>("/v1/agents", { signal }),
  });
}

export function newIdempotencyKey(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function useStartRun(agentId: string) {
  const api = useApi();
  const tenantId = useTenantId();
  const client = useQueryClient();
  return useMutation({
    // One key per dialog submission: a retried request can't start a second run.
    mutationFn: ({ input, idempotencyKey }: { input: string; idempotencyKey: string }) =>
      api.post<AgentRunOut>(
        `/v1/agents/${agentId}/runs`,
        { input },
        { headers: { "Idempotency-Key": idempotencyKey } },
      ),
    onSettled: () => invalidateAgents(client, tenantId),
  });
}

// ----------------------------------------------------------------------------- approvals

export function useApprovals(status: "pending" | "all", enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({ ...approvalsQuery(api, tenantId, status), enabled });
}

/**
 * The approvals a run asked for, by the ids its events carry (`approval_requested`,
 * `approval_decided`). `approvals:decide` only (the API's rule). While the run is active, or a
 * call's outcome isn't recorded yet, they are re-read with the run: the outcome is authoritative
 * and can arrive after the run's own events (Milestone 2.2).
 */
export function useRunApprovals(ids: string[], enabled: boolean, live: boolean) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQueries({
    queries: ids.map((id) => ({
      queryKey: keys.approval(tenantId, id),
      enabled,
      queryFn: ({ signal }: { signal?: AbortSignal }) =>
        api.get<ApprovalOut>(`/v1/approvals/${id}`, { signal }),
      refetchInterval: (query: { state: { data?: ApprovalOut } }) =>
        live || (query.state.data?.executed && !query.state.data.outcome) ? RUN_POLL_MS : false,
      refetchIntervalInBackground: false,
    })),
  });
}

export function useDecideApproval() {
  const api = useApi();
  const tenantId = useTenantId();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      decision,
      note,
    }: {
      id: string;
      decision: "approve" | "reject";
      note: string;
    }) =>
      api.post<ApprovalOut>(`/v1/approvals/${id}/${decision}`, {
        note: note.trim() ? note.trim() : null,
      }),
    onSettled: () => invalidateAgents(client, tenantId),
  });
}

// ----------------------------------------------------------------------------- platform

export function useTools(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.tools(tenantId),
    enabled,
    queryFn: ({ signal }) => api.get<ToolListOut>("/v1/tools", { signal }),
  });
}

export function useToolServers(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.toolServers(tenantId),
    enabled,
    queryFn: ({ signal }) => api.get<ToolServerListOut>("/v1/tools/servers", { signal }),
  });
}

export function useProviders(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.providers(tenantId),
    enabled,
    queryFn: ({ signal }) => api.get<ProviderList>("/v1/llm/providers", { signal }),
    refetchInterval: 30_000,
  });
}

export function useAdminOverview(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.adminOverview(tenantId),
    enabled,
    queryFn: ({ signal }) => api.get<AdminOverview>("/v1/admin/overview", { signal }),
  });
}
