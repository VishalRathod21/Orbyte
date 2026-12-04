/**
 * F Activity: the workspace audit log, `GET /v1/audit-log` (`audit:read`, user sessions only; the
 * route is permission-gated and the backend decides).
 *
 * Filters are the API's own (action, outcome, resource type, from, to) and live in the URL, so a
 * filtered view can be shared. Paging uses the API's cursor. Only fields the API returns are
 * shown; when it gives no actor id, resource or details, the row says so instead of inventing one.
 */
import { useInfiniteQuery } from "@tanstack/react-query";
import { ChevronRight, Copy, ScrollText, SearchX } from "lucide-react";
import { useMemo } from "react";
import { useSearchParams } from "react-router";
import { keys } from "@/api/keys";
import type { AuditEntryOut, AuditPageOut } from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cn";
import {
  EmptyState,
  ErrorState,
  LoadingRegion,
  Skeleton,
  type StatusTone,
} from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { selectClass } from "@/features/settings/parts";
import { useMemberDirectory } from "@/features/settings/queries";
import { UsagePanel } from "./UsagePanel";
import { absoluteTime, relativeTime, shorten } from "@/lib/format";
import {
  actionLabel,
  actorLabel,
  detailRows,
  FILTER_ACTIONS,
  OUTCOMES,
  RESOURCE_TYPES,
} from "./actions";

const OUTCOME_TONE: Record<string, StatusTone> = {
  success: "success",
  failure: "danger",
  denied: "warning",
};
/** A small dot carries the outcome's colour; the word itself stays neutral. */
const OUTCOME_DOT: Record<StatusTone, string> = {
  success: "bg-success",
  warning: "bg-warning",
  danger: "bg-danger",
  info: "bg-info",
  neutral: "bg-neutral",
};
type FilterKey = "action" | "outcome" | "resource_type" | "from" | "to";
const DATE = /^\d{4}-\d{2}-\d{2}$/;

/** URL parameters → API query. Invalid values are ignored rather than sent. */
export function auditQuery(params: URLSearchParams): Record<string, string> {
  const out: Record<string, string> = {};
  const action = params.get("action");
  if (action && FILTER_ACTIONS.includes(action)) out.action = action;
  const outcome = params.get("outcome");
  if (outcome && (OUTCOMES as readonly string[]).includes(outcome)) out.outcome = outcome;
  const type = params.get("resource_type");
  if (type && RESOURCE_TYPES.includes(type)) out.resource_type = type;
  const from = params.get("from");
  if (from && DATE.test(from)) out.from = new Date(`${from}T00:00:00`).toISOString();
  const to = params.get("to");
  if (to && DATE.test(to)) out.to = new Date(`${to}T23:59:59.999`).toISOString();
  return out;
}

export function ActivityPage() {
  const api = useApi();
  const { me, can } = useCurrentSession();
  const [params, setParams] = useSearchParams();
  const filters = useMemo(() => auditQuery(params), [params]);
  const filtered = Object.keys(filters).length > 0;
  // Names for actor ids, when the role may list members; otherwise ids stay generic.
  const directory = useMemberDirectory(can("members:read"));

  const log = useInfiniteQuery({
    queryKey: keys.auditLog(me.tenant.id, filters),
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.get<AuditPageOut>("/v1/audit-log", {
        query: { ...filters, limit: 50, cursor: pageParam },
        signal,
      }),
    getNextPageParam: (last) => last.next_cursor,
  });
  const entries = log.data?.pages.flatMap((p) => p.items) ?? [];

  const setFilter = (name: string, value: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value);
    else next.delete(name);
    setParams(next, { replace: true });
  };
  const value = (name: FilterKey) => params.get(name) ?? "";

  return (
    <div className="flex flex-col gap-4">
      {can("billing:read") ? <UsagePanel tenantId={me.tenant.id} /> : null}
      <p className="text-body text-fg-muted">
        Security-relevant events in this workspace, newest first. Recorded by Orbyte; they
        can&apos;t be edited or deleted.
      </p>
      <div className="flex flex-wrap items-end gap-3">
        <div className="flex flex-col gap-1 text-small text-fg-muted">
          <label htmlFor="activity-event">Event</label>
          <select
            id="activity-event"
            className={selectClass}
            value={value("action")}
            onChange={(e) => setFilter("action", e.target.value)}
          >
            <option value="">All events</option>
            {FILTER_ACTIONS.map((action) => (
              <option key={action} value={action}>
                {action}
              </option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1 text-small text-fg-muted">
          <label htmlFor="activity-outcome">Outcome</label>
          <select
            id="activity-outcome"
            className={selectClass}
            value={value("outcome")}
            onChange={(e) => setFilter("outcome", e.target.value)}
          >
            <option value="">Any</option>
            {OUTCOMES.map((outcome) => (
              <option key={outcome} value={outcome}>
                {outcome}
              </option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1 text-small text-fg-muted">
          <label htmlFor="activity-resource">Resource</label>
          <select
            id="activity-resource"
            className={selectClass}
            value={value("resource_type")}
            onChange={(e) => setFilter("resource_type", e.target.value)}
          >
            <option value="">Any</option>
            {RESOURCE_TYPES.map((type) => (
              <option key={type} value={type}>
                {type.replace("_", " ")}
              </option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1 text-small text-fg-muted">
          <label htmlFor="activity-from">From</label>
          <input
            id="activity-from"
            type="date"
            className={selectClass}
            value={value("from")}
            onChange={(e) => setFilter("from", e.target.value)}
          />
        </div>
        <div className="flex flex-col gap-1 text-small text-fg-muted">
          <label htmlFor="activity-to">To</label>
          <input
            id="activity-to"
            type="date"
            className={selectClass}
            value={value("to")}
            onChange={(e) => setFilter("to", e.target.value)}
          />
        </div>
        {filtered ? (
          <Button variant="ghost" onClick={() => setParams({}, { replace: true })}>
            Clear filters
          </Button>
        ) : null}
      </div>

      {log.isPending ? (
        <LoadingRegion label="Loading activity">
          <div className="overflow-hidden border-y border-border">
            {Array.from({ length: 6 }, (_, i) => (
              <div
                key={i}
                className="flex h-11 items-center gap-4 border-b border-border px-4 last:border-b-0"
              >
                <Skeleton className="h-4 w-24" />
                <Skeleton className="h-4 w-1/3" />
                <Skeleton className="ml-auto h-4 w-16" />
              </div>
            ))}
          </div>
        </LoadingRegion>
      ) : log.isError && !log.data ? (
        <ErrorState
          title="Couldn't load activity"
          error={log.error}
          onRetry={() => void log.refetch()}
        />
      ) : entries.length === 0 ? (
        <div className="border-y border-border">
          {filtered ? (
            <EmptyState
              icon={<SearchX />}
              title="No events match these filters"
              body="Try a wider date range or fewer filters."
              primary={
                <Button variant="secondary" onClick={() => setParams({}, { replace: true })}>
                  Clear filters
                </Button>
              }
            />
          ) : (
            <EmptyState
              icon={<ScrollText />}
              title="No activity recorded yet"
              body="Events appear here as people use this workspace."
            />
          )}
        </div>
      ) : (
        <>
          {log.isError ? (
            <ErrorState
              title="Couldn't load more activity"
              error={log.error}
              onRetry={() => void log.fetchNextPage()}
            />
          ) : null}
          <ul aria-label="Audit events" className="-mx-4 overflow-hidden border-t border-border">
            {entries.map((entry) => (
              <Entry key={entry.id} entry={entry} myId={me.user.id} directory={directory} />
            ))}
          </ul>
          <div className="flex items-center justify-between gap-3">
            <p className="tabular text-small text-fg-muted" data-testid="activity-count">
              {entries.length} {entries.length === 1 ? "event" : "events"} loaded
              {log.hasNextPage ? "; more are available" : ""}
            </p>
            {log.hasNextPage ? (
              <Button
                variant="secondary"
                loading={log.isFetchingNextPage}
                onClick={() => void log.fetchNextPage()}
              >
                Load more
              </Button>
            ) : null}
          </div>
        </>
      )}
    </div>
  );
}

function Entry({
  entry,
  myId,
  directory,
}: {
  entry: AuditEntryOut;
  myId: string;
  directory: ReadonlyMap<string, { email: string; full_name: string }>;
}) {
  const toast = useToast();
  const details = detailRows(entry.details);
  const copy = (text: string) =>
    void navigator.clipboard?.writeText(text).then(
      () => toast({ title: "Reference copied.", tone: "success" }),
      () => toast({ title: "Couldn't copy the reference.", tone: "error" }),
    );
  return (
    <li className="border-b border-border last:border-b-0">
      <details className="group">
        <summary className="flex min-h-9 cursor-pointer list-none flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 hover:bg-surface-hover">
          <ChevronRight
            className="size-3.5 shrink-0 text-fg-muted transition-transform group-open:rotate-90"
            aria-hidden="true"
          />
          <span className="min-w-0 flex-1 basis-64 text-body text-fg">
            {actorLabel(entry, myId, directory)} {actionLabel(entry.action)}
          </span>
          <span className="label inline-flex items-center gap-2">
            <span
              aria-hidden="true"
              className={cn(
                "size-1.5 rounded-full",
                OUTCOME_DOT[OUTCOME_TONE[entry.outcome] ?? "neutral"],
              )}
            />
            {entry.outcome}
          </span>
          <time
            dateTime={entry.created_at}
            title={absoluteTime(entry.created_at)}
            className="w-24 text-right text-small text-fg-muted"
          >
            {relativeTime(entry.created_at)}
          </time>
        </summary>
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 px-4 pb-3 pl-10 text-small">
          <dt className="text-fg-muted">Event</dt>
          <dd className="font-mono text-mono text-fg">{entry.action}</dd>
          <dt className="text-fg-muted">When</dt>
          <dd className="text-fg">{absoluteTime(entry.created_at)}</dd>
          <dt className="text-fg-muted">Actor</dt>
          <dd className="text-fg">
            {entry.actor_type}
            {entry.actor_id ? (
              <span className="font-mono text-mono text-fg-muted">
                {" "}
                · {shorten(entry.actor_id)}
              </span>
            ) : (
              <span className="text-fg-muted"> · no id recorded</span>
            )}
          </dd>
          <dt className="text-fg-muted">Resource</dt>
          <dd className="text-fg">
            {entry.resource_type ? (
              <>
                {entry.resource_type.replace("_", " ")}
                {entry.resource_id ? (
                  <span className="font-mono text-mono text-fg-muted">
                    {" "}
                    · {shorten(entry.resource_id)}
                  </span>
                ) : null}
              </>
            ) : (
              <span className="text-fg-muted">Not recorded for this event</span>
            )}
          </dd>
          {entry.ip ? (
            <>
              <dt className="text-fg-muted">IP address</dt>
              <dd className="font-mono text-mono text-fg">{entry.ip}</dd>
            </>
          ) : null}
          {entry.user_agent ? (
            <>
              <dt className="text-fg-muted">Browser or client</dt>
              <dd className="break-words text-fg">{entry.user_agent}</dd>
            </>
          ) : null}
          {details.map(([key, value]) => (
            <div key={key} className="contents">
              <dt className="text-fg-muted">{key.replace(/_/g, " ")}</dt>
              <dd className="break-words text-fg">{value}</dd>
            </div>
          ))}
          {entry.request_id ? (
            <>
              <dt className="text-fg-muted">Reference</dt>
              <dd className="flex items-center gap-1.5 font-mono text-mono text-fg">
                <span className="break-all">{entry.request_id}</span>
                <button
                  type="button"
                  aria-label="Copy reference"
                  className="rounded p-0.5 text-fg-muted hover:text-fg"
                  onClick={() => copy(entry.request_id ?? "")}
                >
                  <Copy className="size-3.5" aria-hidden="true" />
                </button>
              </dd>
            </>
          ) : null}
        </dl>
      </details>
    </li>
  );
}
