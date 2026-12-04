/**
 * Settings data. Every key starts with ["t", tenantId], so nothing here survives a workspace
 * change. Endpoints and permissions: docs/frontend.md, "Settings and Activity (G2.18)".
 *
 * One-time secrets (an API key's secret, an invitation token) are returned by plain calls, not
 * TanStack mutations or queries, so they are never held in the query or mutation cache: the
 * caller keeps them in component state for as long as the dialog is open, and nowhere else.
 */
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import type { ApiClient } from "@/api/client";
import { keys } from "@/api/keys";
import type {
  ApiKeyCreated,
  ApiKeyPage,
  InvitationCreated,
  InvitationPage,
  MemberOut,
  MemberPage,
  RetentionOut,
  RetentionUpdate,
  RoleOut,
  TenantDetail,
} from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";

export const QUALITY_SETTING = "quality_models_enabled";
export const EXTERNAL_SETTING = "external_inference_enabled";

/** The backend opts in only for the JSON value `true` (not 1, not "true"). */
export function settingEnabled(tenant: TenantDetail | undefined, key: string): boolean {
  return tenant?.settings[key] === true;
}

function useTenantId(): string {
  return useCurrentSession().me.tenant.id;
}

// ----------------------------------------------------------------------------- workspace

export function useWorkspace(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.workspace(tenantId),
    enabled,
    queryFn: ({ signal }) => api.get<TenantDetail>("/v1/tenant", { signal }),
  });
}

// ----------------------------------------------------------------------------- retention

/** Milestone 4.1: `GET /v1/retention` (tenant:read). */
export function useRetention() {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.retention(tenantId),
    queryFn: ({ signal }) => api.get<RetentionOut>("/v1/retention", { signal }),
  });
}

/** `PUT /v1/retention`: owners only (the server and the database both check). Only the fields
 * sent change; `null` returns one to the platform default. */
export function useUpdateRetention() {
  const api = useApi();
  const client = useQueryClient();
  const tenantId = useTenantId();
  return useMutation({
    mutationFn: (body: RetentionUpdate) =>
      api.request<RetentionOut>("PUT", "/v1/retention", { body }),
    onSuccess: (policy) => client.setQueryData(keys.retention(tenantId), policy),
    onSettled: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: keys.retention(tenantId) }),
        client.invalidateQueries({ queryKey: keys.audit(tenantId) }),
      ]),
  });
}

export function useRenameWorkspace() {
  const api = useApi();
  const client = useQueryClient();
  const tenantId = useTenantId();
  const { refetchMe } = useCurrentSession();
  return useMutation({
    // `name` alone: the settings object is not sent, so it cannot be overwritten.
    mutationFn: (name: string) => api.patch<TenantDetail>("/v1/tenant", { name }),
    onSuccess: (tenant) => {
      client.setQueryData(keys.workspace(tenantId), tenant);
      refetchMe(); // the switcher shows the name from /v1/me
    },
    onSettled: () => client.invalidateQueries({ queryKey: keys.workspace(tenantId) }),
  });
}

/**
 * Change one key of the workspace settings.
 *
 * `PATCH /v1/tenant` REPLACES the whole settings object and has no version check (BD-8). To avoid
 * overwriting unrelated keys this reads the settings again immediately before writing, changes
 * only `key`, and sends the result. A change made by someone else in the few milliseconds between
 * the read and the write could still be lost; that window cannot be closed without backend
 * support. The caller refetches afterwards and shows what the server stored.
 */
export async function writeSetting(
  api: ApiClient,
  key: string,
  enabled: boolean,
): Promise<TenantDetail> {
  const fresh = await api.get<TenantDetail>("/v1/tenant");
  // Every other key is carried over unchanged; only `key` is set or left out.
  const settings: Record<string, unknown> = Object.fromEntries(
    Object.entries(fresh.settings).filter(([name]) => name !== key),
  );
  if (enabled) settings[key] = true;
  return api.patch<TenantDetail>("/v1/tenant", { settings });
}

export function useSetQuality() {
  const api = useApi();
  const client = useQueryClient();
  const tenantId = useTenantId();
  return useMutation({
    mutationFn: (enabled: boolean) => writeSetting(api, QUALITY_SETTING, enabled),
    onSuccess: (tenant) => client.setQueryData(keys.workspace(tenantId), tenant),
    onSettled: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: keys.workspace(tenantId) }),
        // Model availability depends on this setting.
        client.invalidateQueries({ queryKey: keys.models(tenantId) }),
        client.invalidateQueries({ queryKey: keys.audit(tenantId) }),
      ]),
  });
}

// ----------------------------------------------------------------------------- members, roles

export type MemberStatusFilter = "active" | "revoked";

export function useMembers(status: MemberStatusFilter = "active", enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useInfiniteQuery({
    queryKey: keys.memberList(tenantId, status),
    enabled,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.get<MemberPage>("/v1/members", {
        query: { status, limit: 50, cursor: pageParam },
        signal,
      }),
    getNextPageParam: (last) => last.next_cursor,
  });
}

export function useRoles(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useQuery({
    queryKey: keys.roles(tenantId),
    enabled,
    staleTime: 10 * 60_000,
    queryFn: ({ signal }) => api.get<RoleOut[]>("/v1/roles", { signal }),
  });
}

/**
 * Names for user ids (audit actors, "invited by", "created by"): the first 100 members of any
 * status. Ids that are not in it are shown as ids, never guessed.
 */
export function useMemberDirectory(enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  const query = useQuery({
    queryKey: keys.memberList(tenantId, "directory"),
    enabled,
    staleTime: 5 * 60_000,
    queryFn: ({ signal }) =>
      api.get<MemberPage>("/v1/members", { query: { status: "all", limit: 100 }, signal }),
  });
  return useMemo(() => {
    const byUser = new Map<string, MemberOut["user"]>();
    for (const member of query.data?.items ?? []) byUser.set(member.user.id, member.user);
    return byUser;
  }, [query.data]);
}

function useInvalidateMembers() {
  const client = useQueryClient();
  const tenantId = useTenantId();
  return () =>
    Promise.all([
      client.invalidateQueries({ queryKey: keys.members(tenantId) }),
      client.invalidateQueries({ queryKey: keys.invitations(tenantId) }),
      client.invalidateQueries({ queryKey: keys.audit(tenantId) }),
    ]);
}

export function useChangeRole() {
  const api = useApi();
  const invalidate = useInvalidateMembers();
  return useMutation({
    mutationFn: ({ membershipId, role }: { membershipId: string; role: string }) =>
      api.patch<MemberOut>(`/v1/members/${membershipId}`, { role }),
    onSettled: invalidate,
  });
}

export function useRemoveMember() {
  const api = useApi();
  const invalidate = useInvalidateMembers();
  return useMutation({
    mutationFn: (membershipId: string) => api.delete(`/v1/members/${membershipId}`),
    onSettled: invalidate,
  });
}

// ----------------------------------------------------------------------------- invitations

export type InvitationStatusFilter = "pending" | "expired" | "accepted" | "revoked";

export function useInvitations(status: InvitationStatusFilter, enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useInfiniteQuery({
    queryKey: keys.invitationList(tenantId, status),
    enabled,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.get<InvitationPage>("/v1/invitations", {
        query: { status, limit: 50, cursor: pageParam },
        signal,
      }),
    getNextPageParam: (last) => last.next_cursor,
  });
}

/** Not a mutation hook on purpose: the response carries the one-time token (see file header). */
export function createInvitation(
  api: ApiClient,
  email: string,
  role: string,
): Promise<InvitationCreated> {
  return api.post<InvitationCreated>("/v1/invitations", { email, role });
}

export function useRevokeInvitation() {
  const api = useApi();
  const invalidate = useInvalidateMembers();
  return useMutation({
    mutationFn: (id: string) => api.delete(`/v1/invitations/${id}`),
    onSettled: invalidate,
  });
}

export { useInvalidateMembers };

// ----------------------------------------------------------------------------- API keys

export type ApiKeyStatusFilter = "active" | "expired" | "revoked";

export function useApiKeys(status: ApiKeyStatusFilter, enabled = true) {
  const api = useApi();
  const tenantId = useTenantId();
  return useInfiniteQuery({
    queryKey: keys.apiKeyList(tenantId, status),
    enabled,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.get<ApiKeyPage>("/v1/api-keys", {
        query: { status, limit: 50, cursor: pageParam },
        signal,
      }),
    getNextPageParam: (last) => last.next_cursor,
  });
}

/** Not a mutation hook on purpose: the response carries the one-time secret. */
export function createApiKey(
  api: ApiClient,
  body: { name: string; role: string; expires_at?: string },
): Promise<ApiKeyCreated> {
  return api.post<ApiKeyCreated>("/v1/api-keys", body);
}

export function useInvalidateApiKeys() {
  const client = useQueryClient();
  const tenantId = useTenantId();
  return () =>
    Promise.all([
      client.invalidateQueries({ queryKey: keys.apiKeys(tenantId) }),
      client.invalidateQueries({ queryKey: keys.audit(tenantId) }),
    ]);
}

export function useRevokeApiKey() {
  const api = useApi();
  const invalidate = useInvalidateApiKeys();
  return useMutation({
    mutationFn: (id: string) => api.delete(`/v1/api-keys/${id}`),
    onSettled: invalidate,
  });
}

// ----------------------------------------------------------------------------- password

/**
 * Not a mutation hook on purpose: TanStack keeps a mutation's variables in its cache for minutes,
 * and these are passwords. A plain call leaves nothing behind once the promise settles.
 * A 401 here means "wrong current password", not an expired session.
 */
export function changePassword(
  api: ApiClient,
  body: { current_password: string; new_password: string },
): Promise<undefined> {
  return api.post<undefined>("/v1/me/password", body, { unauthorizedIsError: true });
}

// ----------------------------------------------------------------------------- role rules

/** API keys may only carry these roles (backend: API_KEY_ALLOWED_ROLES), at or below the creator. */
export const API_KEY_ROLES = ["developer", "member", "viewer"] as const;

export function rankOf(roles: readonly RoleOut[] | undefined, name: string): number | null {
  return roles?.find((r) => r.name === name)?.rank ?? null;
}

/** Roles the caller may assign: at or below their own rank (the backend's authority rule). */
export function assignableRoles(roles: readonly RoleOut[] | undefined, myRole: string): RoleOut[] {
  const mine = rankOf(roles, myRole);
  if (!roles || mine === null) return [];
  return roles.filter((r) => r.rank <= mine).sort((a, b) => b.rank - a.rank);
}
