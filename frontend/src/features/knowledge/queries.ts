/**
 * Document queries and mutations. Every key starts with ["t", tenantId, "documents"], so a
 * workspace's documents can never be read from another workspace's cache entry, and one prefix
 * invalidates everything after a change.
 *
 * Polling has one owner per screen: the list (Knowledge Base) or the summary (Overview). Each
 * poll also writes the fresh documents into the per-document cache, so an open detail panel
 * updates without polling the same document a second time; the detail query polls only when no
 * active list covers its document (a deep link).
 */
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useMemo, useRef } from "react";
import { isApiError } from "@/api/errors";
import { keys } from "@/api/keys";
import type {
  AuditPageOut,
  BulkReindexIn,
  BulkReindexOut,
  DocumentOut,
  DocumentPageOut,
  IndexStatusOut,
  ReindexOut,
  TrustDecision,
  TrustFilter,
} from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import { createPoller, isActive } from "./polling";

export const PAGE_SIZE = 50;
export const SUMMARY_PAGE_SIZE = 100;
export const SUMMARY_MAX_PAGES = 5;

/** The part of TanStack's InfiniteData this module reads. */
type Pages = { pages: DocumentPageOut[] };

export function flatten(data: Pages | undefined): DocumentOut[] {
  return data?.pages.flatMap((page) => page.items) ?? [];
}

function remember(client: QueryClient, tenantId: string, docs: readonly DocumentOut[]): void {
  for (const doc of docs) client.setQueryData(keys.document(tenantId, doc.id), doc);
}

/** Is this document in the data of a list or summary query that is mounted right now? */
function coveredByActiveList(client: QueryClient, tenantId: string, id: string): boolean {
  const prefix = keys.documents(tenantId);
  return client
    .getQueryCache()
    .findAll({ queryKey: prefix, type: "active" })
    .some((query) => {
      const kind = query.queryKey[3];
      const data = query.state.data;
      if (kind === "list") return flatten(data as Pages | undefined).some((d) => d.id === id);
      if (kind === "summary") {
        return ((data as DocumentSummary | undefined)?.items ?? []).some((d) => d.id === id);
      }
      return false;
    });
}

// ----------------------------------------------------------------------------- lists

/** One page-by-page list (newest first), optionally narrowed by trust on the server. */
export function useDocumentList(trust: TrustFilter | null, options: { enabled?: boolean } = {}) {
  const api = useApi();
  const client = useQueryClient();
  const { me } = useCurrentSession();
  const tenantId = me.tenant.id;
  const poller = useRef(createPoller()).current;
  return useInfiniteQuery({
    queryKey: keys.documentList(tenantId, trust),
    enabled: options.enabled ?? true,
    initialPageParam: null as string | null,
    queryFn: async ({ pageParam, signal }) => {
      const page = await api.get<DocumentPageOut>("/v1/documents", {
        query: { limit: PAGE_SIZE, cursor: pageParam, trust },
        signal,
      });
      remember(client, tenantId, page.items);
      return page;
    },
    getNextPageParam: (last) => last.next_cursor,
    refetchInterval: (query) => poller(flatten(query.state.data)),
    refetchIntervalInBackground: false,
  });
}

export interface DocumentSummary {
  items: DocumentOut[];
  /** False when the workspace has more documents than were loaded: counts are lower bounds. */
  complete: boolean;
}

/** Up to 5 pages of 100, for the Overview tiles (no stats API: BD-9). */
export function useDocumentSummary() {
  const api = useApi();
  const client = useQueryClient();
  const { me } = useCurrentSession();
  const tenantId = me.tenant.id;
  const poller = useRef(createPoller()).current;
  return useQuery({
    queryKey: keys.documentSummary(tenantId),
    queryFn: async ({ signal }): Promise<DocumentSummary> => {
      const items: DocumentOut[] = [];
      let cursor: string | null = null;
      for (let page = 0; page < SUMMARY_MAX_PAGES; page += 1) {
        const result: DocumentPageOut = await api.get<DocumentPageOut>("/v1/documents", {
          query: { limit: SUMMARY_PAGE_SIZE, cursor },
          signal,
        });
        items.push(...result.items);
        cursor = result.next_cursor;
        if (!cursor) break;
      }
      remember(client, tenantId, items);
      return { items, complete: cursor === null };
    },
    refetchInterval: (query) => poller(query.state.data?.items),
    refetchIntervalInBackground: false,
  });
}

/** Flagged documents waiting for review; `more` means the count is a lower bound. */
export function useFlaggedCount(enabled = true): { count: number | null; more: boolean } {
  const list = useDocumentList("flagged", { enabled });
  return useMemo(
    () => ({
      count: list.data ? flatten(list.data).length : null,
      more: Boolean(list.hasNextPage),
    }),
    [list.data, list.hasNextPage],
  );
}

// ----------------------------------------------------------------------------- one document

export function useDocument(id: string | undefined) {
  const api = useApi();
  const client = useQueryClient();
  const { me } = useCurrentSession();
  const tenantId = me.tenant.id;
  const poller = useRef(createPoller()).current;
  return useQuery({
    queryKey: keys.document(tenantId, id ?? "none"),
    enabled: Boolean(id),
    queryFn: ({ signal }) => api.get<DocumentOut>(`/v1/documents/${id}`, { signal }),
    // A deleted or foreign document is a definite answer, not something to retry.
    retry: (count, error) => !(isApiError(error) && error.kind === "http") && count < 2,
    refetchInterval: (query) => {
      const doc = query.state.data;
      if (!doc || !id || coveredByActiveList(client, tenantId, id)) return false;
      return poller([doc]);
    },
    refetchIntervalInBackground: false,
  });
}

/** Stored chunks against indexed vectors. Fetched on demand ("Check index"). */
export function useIndexStatus(id: string, enabled: boolean) {
  const api = useApi();
  const { me } = useCurrentSession();
  return useQuery({
    queryKey: keys.indexStatus(me.tenant.id, id),
    enabled,
    queryFn: ({ signal }) =>
      api.get<IndexStatusOut>(`/v1/documents/${id}/index-status`, { signal }),
    staleTime: 0,
    retry: false,
  });
}

// ----------------------------------------------------------------------------- mutations

function useInvalidateDocuments() {
  const client = useQueryClient();
  const { me } = useCurrentSession();
  const tenantId = me.tenant.id;
  return useMemo(
    () => ({
      tenantId,
      all: () => client.invalidateQueries({ queryKey: keys.documents(tenantId) }),
      activity: () => client.invalidateQueries({ queryKey: keys.recentActivity(tenantId) }),
      put: (doc: DocumentOut) => client.setQueryData(keys.document(tenantId, doc.id), doc),
      drop: (id: string) => {
        client.removeQueries({ queryKey: keys.document(tenantId, id) });
        client.removeQueries({ queryKey: keys.indexStatus(tenantId, id) });
      },
    }),
    [client, tenantId],
  );
}

/** Soft delete: the document leaves retrieval immediately. */
export function useDeleteDocument() {
  const api = useApi();
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: (id: string) => api.delete(`/v1/documents/${id}`),
    onSuccess: (_data, id) => invalidate.drop(id),
    // Also after a failure: a 404 means it is already gone, so the lists must catch up.
    onSettled: () => Promise.all([invalidate.all(), invalidate.activity()]),
  });
}

export function useRetryIngestion() {
  const api = useApi();
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: (id: string) => api.post<DocumentOut>(`/v1/documents/${id}/ingestion`),
    onSuccess: (doc) => invalidate.put(doc),
    onSettled: () => invalidate.all(),
  });
}

/** Re-index never changes trust (ADR-0033); it only rebuilds vectors from stored chunks. */
export function useReindex() {
  const api = useApi();
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: (id: string) => api.post<ReindexOut>(`/v1/documents/${id}/reindex`),
    onSettled: () => invalidate.all(),
  });
}

export function useReviewTrust() {
  const api = useApi();
  const invalidate = useInvalidateDocuments();
  return useMutation({
    mutationFn: ({ id, decision }: { id: string; decision: TrustDecision }) =>
      api.post<DocumentOut>(`/v1/documents/${id}/trust`, { decision }),
    onSuccess: (doc) => invalidate.put(doc),
    onSettled: () => Promise.all([invalidate.all(), invalidate.activity()]),
  });
}

/** One page of the workspace re-index (the dialog loops over `next_after`). */
export function useBulkReindexPage() {
  const api = useApi();
  return useMutation({
    mutationFn: (body: BulkReindexIn) => api.post<BulkReindexOut>("/v1/documents/reindex", body),
  });
}

// ----------------------------------------------------------------------------- activity

export function useRecentActivity(enabled: boolean) {
  const api = useApi();
  const { me } = useCurrentSession();
  return useQuery({
    queryKey: keys.recentActivity(me.tenant.id),
    enabled,
    queryFn: ({ signal }) =>
      api.get<AuditPageOut>("/v1/audit-log", { query: { limit: 5 }, signal }),
  });
}

/** Which review decisions the backend's state machine allows from a trust level. */
export function allowedDecisions(doc: DocumentOut): TrustDecision[] {
  const level = doc.trust?.level;
  if (!level) return []; // not screened: 409 document_not_screened
  const out: TrustDecision[] = [];
  if (level === "flagged" || level === "quarantined") out.push("approve");
  if (level === "clean" || level === "flagged" || level === "approved") out.push("quarantine");
  return out;
}

/** A queued document normally starts within seconds; after this long, offer a manual retry. */
export const PENDING_RETRY_AFTER_MS = 2 * 60_000;

/**
 * The backend accepts a retry for `failed`, `pending` and abandoned `processing` (409 otherwise).
 * The UI offers it for failed and abandoned ones, and for `pending` only once it has clearly
 * waited too long (the task message was probably never delivered).
 */
export function canRetryIngestion(doc: DocumentOut, now: number = Date.now()): boolean {
  const ingestion = doc.ingestion;
  if (!ingestion) return false;
  if (ingestion.status === "failed") return true;
  if (ingestion.status === "pending") {
    return now - new Date(ingestion.updated_at).getTime() > PENDING_RETRY_AFTER_MS;
  }
  return ingestion.status === "processing" && !isActive(doc, now);
}

export function canReindex(doc: DocumentOut): boolean {
  return doc.ingestion?.status === "ready";
}
