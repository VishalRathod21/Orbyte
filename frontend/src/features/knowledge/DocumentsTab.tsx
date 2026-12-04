/**
 * D1 Document list. Server-side: newest-first pages and the trust filter. Client-side (clearly
 * labelled): filename and status filters over the pages loaded so far, because the API has no
 * search or sort (BD-9).
 */
import { useQueryClient } from "@tanstack/react-query";
import { FileText, FolderOpen, MoreHorizontal, SearchX } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { keys } from "@/api/keys";
import type { DocumentOut, IngestionStatus, TrustFilter } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { Tooltip } from "@/components/ui/tooltip";
import { formatBytes } from "@/lib/documentFiles";
import { absoluteTime, relativeTime } from "@/lib/format";
import { useMediaQuery } from "@/lib/useMediaQuery";
import { DocumentPanel } from "./DocumentPanel";
import { flatten, useDocumentList } from "./queries";
import { IngestionStatusLabel, INGESTION_LABEL, TRUST_LABEL, TrustBadge } from "./status";
import { useDocumentActions, type DocumentActions } from "./useDocumentActions";
import { useUploads } from "./UploadProvider";

const TRUST_FILTERS: TrustFilter[] = ["clean", "flagged", "approved", "quarantined", "unscreened"];
const STATUS_FILTERS: IngestionStatus[] = ["pending", "processing", "ready", "failed", "cancelled"];

const selectClass =
  "h-8 rounded-md border border-border-strong bg-surface px-2 text-body text-fg focus-visible:border-focus";

function isTrust(value: string | null): value is TrustFilter {
  return value !== null && (TRUST_FILTERS as string[]).includes(value);
}

function isStatus(value: string | null): value is IngestionStatus {
  return value !== null && (STATUS_FILTERS as string[]).includes(value);
}

export function DocumentsTab() {
  const { me } = useCurrentSession();
  const { documentId } = useParams();
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const client = useQueryClient();
  const uploads = useUploads();
  const tenantId = me.tenant.id;
  const base = `/w/${me.tenant.slug}/knowledge`;
  const search = params.toString() ? `?${params.toString()}` : "";

  const trust = isTrust(params.get("trust")) ? (params.get("trust") as TrustFilter) : null;
  const status = isStatus(params.get("status")) ? (params.get("status") as IngestionStatus) : null;
  const text = params.get("q") ?? "";

  const list = useDocumentList(trust);
  const loaded = useMemo(() => flatten(list.data), [list.data]);
  const visible = useMemo(() => {
    const needle = text.trim().toLowerCase();
    return loaded.filter(
      (doc) =>
        (!status || doc.ingestion?.status === status) &&
        (!needle || doc.filename.toLowerCase().includes(needle)),
    );
  }, [loaded, status, text]);

  const actions = useDocumentActions({
    onDeleted: (doc) => {
      if (doc.id === documentId) navigate(`${base}${search}`, { replace: true });
    },
  });

  const setFilter = (name: string, value: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value);
    else next.delete(name);
    setParams(next, { replace: true });
  };
  const filtered = Boolean(trust || status || text.trim());

  // Announce processing results, and refresh the other lists (review count, other filters) when
  // a document reaches a final state.
  const [announcement, setAnnouncement] = useState("");
  const seen = useRef(new Map<string, IngestionStatus | undefined>());
  useEffect(() => {
    const finished: string[] = [];
    for (const doc of loaded) {
      const before = seen.current.get(doc.id);
      const now = doc.ingestion?.status;
      if (
        (before === "pending" || before === "processing") &&
        now &&
        now !== before &&
        now !== "processing"
      ) {
        finished.push(
          `${doc.filename} ${now === "ready" ? "is ready" : `: ${INGESTION_LABEL[now].toLowerCase()}`}`,
        );
      }
      seen.current.set(doc.id, now);
    }
    if (finished.length === 0) return;
    setAnnouncement(finished.join(". "));
    void client.invalidateQueries({
      queryKey: keys.documentLists(tenantId),
      predicate: (query) =>
        (query.queryKey[4] as { trust?: string | null } | undefined)?.trust !== trust,
    });
    void client.invalidateQueries({ queryKey: keys.documentSummary(tenantId) });
  }, [loaded, client, tenantId, trust]);

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <div className="w-full sm:w-64">
          <label htmlFor="doc-filter" className="sr-only">
            Filter loaded documents by name
          </label>
          <Input
            id="doc-filter"
            type="search"
            placeholder="Filter loaded documents…"
            value={text}
            onChange={(event) => setFilter("q", event.target.value)}
          />
        </div>
        <label className="flex items-center gap-2 text-small text-fg-muted">
          Trust
          <select
            className={selectClass}
            value={trust ?? ""}
            onChange={(event) => setFilter("trust", event.target.value)}
          >
            <option value="">All</option>
            {TRUST_FILTERS.map((value) => (
              <option key={value} value={value}>
                {TRUST_LABEL[value]}
              </option>
            ))}
          </select>
        </label>
        <label className="flex items-center gap-2 text-small text-fg-muted">
          Status
          <select
            className={selectClass}
            value={status ?? ""}
            onChange={(event) => setFilter("status", event.target.value)}
          >
            <option value="">All (loaded)</option>
            {STATUS_FILTERS.map((value) => (
              <option key={value} value={value}>
                {INGESTION_LABEL[value]}
              </option>
            ))}
          </select>
        </label>
        {list.data ? (
          <p className="tabular ml-auto text-small text-fg-muted" data-testid="doc-count">
            Showing {visible.length} of {list.hasNextPage ? "≥ " : ""}
            {loaded.length} loaded
          </p>
        ) : null}
      </div>

      <p role="status" aria-live="polite" className="sr-only">
        {announcement}
      </p>

      {list.isPending ? (
        <TableSkeleton />
      ) : list.isError && !list.data ? (
        <ErrorState
          title="Couldn't load documents"
          error={list.error}
          onRetry={() => void list.refetch()}
        />
      ) : loaded.length === 0 && !filtered ? (
        <div className="border-y border-border">
          <EmptyState
            icon={<FolderOpen />}
            title="No documents yet"
            body="Upload text or Markdown files to start asking questions."
            primary={
              uploads.allowed ? (
                <Button variant="primary" onClick={() => uploads.openDialog()}>
                  Upload documents
                </Button>
              ) : undefined
            }
          />
        </div>
      ) : visible.length === 0 ? (
        <div className="border-y border-border">
          <EmptyState
            icon={<SearchX />}
            title="No documents match these filters"
            body={
              list.hasNextPage
                ? "Name and status filters only look at the documents loaded so far."
                : "Try different filters."
            }
            primary={
              <Button variant="secondary" onClick={() => setParams({}, { replace: true })}>
                Clear filters
              </Button>
            }
            secondary={
              list.hasNextPage ? (
                <Button
                  variant="ghost"
                  loading={list.isFetchingNextPage}
                  onClick={() => void list.fetchNextPage()}
                >
                  Load more
                </Button>
              ) : undefined
            }
          />
        </div>
      ) : (
        <>
          {list.isError ? (
            <ErrorState
              title="Couldn't refresh documents"
              error={list.error}
              onRetry={() => void list.refetch()}
            />
          ) : null}
          <DocumentTable docs={visible} base={base} search={search} actions={actions} />
          {list.hasNextPage ? (
            <div className="flex justify-center">
              <Button
                variant="secondary"
                loading={list.isFetchingNextPage}
                onClick={() => void list.fetchNextPage()}
              >
                Load more
              </Button>
            </div>
          ) : null}
        </>
      )}

      {actions.dialogs}
      {documentId ? (
        <DocumentPanel
          documentId={documentId}
          actions={actions}
          onClose={() => navigate(`${base}${search}`)}
        />
      ) : null}
    </div>
  );
}

function TableSkeleton() {
  return (
    <LoadingRegion label="Loading documents">
      <div className="-mx-4 overflow-hidden">
        {Array.from({ length: 6 }, (_, i) => (
          <div
            key={i}
            className="flex h-11 items-center gap-4 border-b border-border px-4 last:border-b-0"
          >
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-4 w-20" />
            <Skeleton className="h-4 w-16" />
            <Skeleton className="ml-auto h-4 w-16" />
          </div>
        ))}
      </div>
    </LoadingRegion>
  );
}

function DocumentTable({
  docs,
  base,
  search,
  actions,
}: {
  docs: DocumentOut[];
  base: string;
  search: string;
  actions: DocumentActions;
}) {
  const navigate = useNavigate();
  const wide = useMediaQuery("(min-width: 640px)");
  const th = "label h-10 px-4 text-left";
  return (
    <div className="-mx-4 overflow-x-auto">
      <table className="w-full border-collapse">
        <caption className="sr-only">Documents in this workspace, newest first</caption>
        <thead>
          <tr className="border-b border-border">
            <th scope="col" className={th}>
              Name
            </th>
            <th scope="col" className={th}>
              Status
            </th>
            {wide ? (
              <th scope="col" className={th}>
                Trust
              </th>
            ) : null}
            <th scope="col" className={`${th} hidden text-right lg:table-cell`}>
              Chunks
            </th>
            <th scope="col" className={`${th} hidden md:table-cell`}>
              Uploaded
            </th>
            <th scope="col" className={`${th} w-12`}>
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {docs.map((doc) => (
            <tr
              key={doc.id}
              className="h-[52px] cursor-pointer border-b border-border transition-colors hover:bg-surface-hover"
              onClick={() => navigate(`${base}/${doc.id}${search}`)}
            >
              <td className="w-full max-w-0 px-4">
                <div className="flex min-w-0 items-center gap-2.5">
                  <FileText className="size-4 shrink-0 text-fg-subtle" aria-hidden="true" />
                  <div className="min-w-0">
                    <Link
                      to={`${base}/${doc.id}${search}`}
                      onClick={(event) => event.stopPropagation()}
                      className="block truncate rounded text-body font-medium text-fg hover:underline"
                    >
                      {doc.filename}
                    </Link>
                    <span className="tabular flex items-center gap-2 whitespace-nowrap text-caption font-normal text-fg-subtle">
                      {formatBytes(doc.size_bytes)}
                      {/* Phones have no Trust column: the badge moves under the name. */}
                      {wide ? null : <TrustBadge doc={doc} />}
                    </span>
                  </div>
                </div>
              </td>
              <td className="whitespace-nowrap px-4">
                <IngestionStatusLabel doc={doc} />
              </td>
              {wide ? (
                <td className="whitespace-nowrap px-4">
                  <TrustBadge doc={doc} />
                </td>
              ) : null}
              <td className="tabular hidden px-4 text-right text-small text-fg-muted lg:table-cell">
                {doc.ingestion?.chunk_count ?? "—"}
              </td>
              <td className="hidden whitespace-nowrap px-4 text-small text-fg-muted md:table-cell">
                <Tooltip content={absoluteTime(doc.created_at)} side="top">
                  <time dateTime={doc.created_at}>{relativeTime(doc.created_at)}</time>
                </Tooltip>
              </td>
              <td className="px-2 text-right">
                <RowMenu doc={doc} base={base} search={search} actions={actions} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function RowMenu({
  doc,
  base,
  search,
  actions,
}: {
  doc: DocumentOut;
  base: string;
  search: string;
  actions: DocumentActions;
}) {
  const navigate = useNavigate();
  const toast = useToast();
  const can = actions.available(doc);
  const busy = actions.busy.has(doc.id);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          aria-label={`Actions for ${doc.filename}`}
          onClick={(event) => event.stopPropagation()}
        >
          <MoreHorizontal aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" onClick={(event) => event.stopPropagation()}>
        <DropdownMenuItem onSelect={() => navigate(`${base}/${doc.id}${search}`)}>
          View details
        </DropdownMenuItem>
        {can.retry ? (
          <DropdownMenuItem disabled={busy} onSelect={() => actions.retry(doc)}>
            Retry processing
          </DropdownMenuItem>
        ) : null}
        {can.reindex ? (
          <DropdownMenuItem disabled={busy} onSelect={() => actions.reindex(doc)}>
            Re-index
          </DropdownMenuItem>
        ) : null}
        {can.approve ? (
          <DropdownMenuItem disabled={busy} onSelect={() => actions.requestTrust(doc, "approve")}>
            Approve…
          </DropdownMenuItem>
        ) : null}
        {can.quarantine ? (
          <DropdownMenuItem
            disabled={busy}
            onSelect={() => actions.requestTrust(doc, "quarantine")}
          >
            Quarantine…
          </DropdownMenuItem>
        ) : null}
        <DropdownMenuItem
          onSelect={() => {
            void navigator.clipboard?.writeText(doc.id).then(
              () => toast({ title: "Document ID copied.", tone: "success" }),
              () => toast({ title: "Couldn't copy the ID.", tone: "error" }),
            );
          }}
        >
          Copy document ID
        </DropdownMenuItem>
        {can.remove ? (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuItem
              destructive
              disabled={busy}
              onSelect={() => actions.requestDelete(doc)}
            >
              Delete…
            </DropdownMenuItem>
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
