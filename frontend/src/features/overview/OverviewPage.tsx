/**
 * B Overview: the workspace at a glance, built only from data the API returns.
 *
 * - Counts come from the documents list (up to 5 pages of 100). There is no stats API (BD-9), so
 *   when the workspace has more documents the tiles say "≥ N" instead of guessing.
 * - "Needs review" is the server-side flagged list.
 * - Recent activity is the audit log, shown only with `audit:read`.
 * - Operations (OperationsBand.tsx): agent runs, approvals, tools and model calls from
 *   GET /v1/admin/overview and GET /v1/agent-runs, each shown only to roles that can read it.
 */
import { ArrowRight, Check, FileText, MessageSquareText, Upload, UserPlus } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router";
import type { AuditEntryOut, DocumentOut } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button, buttonVariants } from "@/components/ui/button";
import { ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { relativeTime } from "@/lib/format";
import { actionLabel, actorLabel } from "@/features/activity/actions";
import { useAsk } from "@/features/ask/AskProvider";
import { turnSummary } from "@/features/ask/askSession";
import { isActive } from "@/features/knowledge/polling";
import {
  useDocumentSummary,
  useFlaggedCount,
  useRecentActivity,
} from "@/features/knowledge/queries";
import { IngestionStatusLabel, TrustBadge } from "@/features/knowledge/status";
import { useUploads } from "@/features/knowledge/UploadProvider";
import { OperationsBand } from "./OperationsBand";

function activityText(entry: AuditEntryOut, myId: string): string {
  const detail =
    entry.action === "document.trust_changed" && typeof entry.details?.new === "string"
      ? ` (${entry.details.new})`
      : "";
  return `${actorLabel(entry, myId)} ${actionLabel(entry.action)}${detail}`;
}

function Card({
  title,
  action,
  children,
}: {
  title: string;
  action?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section>
      <div className="flex h-10 items-center justify-between border-b border-border">
        <h2 className="label">{title}</h2>
        {action}
      </div>
      {children}
    </section>
  );
}

function Tile({
  label,
  value,
  to,
  loading,
}: {
  label: string;
  value: string;
  to: string;
  loading: boolean;
}) {
  return (
    <Link
      to={to}
      className="group flex flex-col gap-3 py-6 transition-colors sm:px-6 sm:first:pl-0 lg:py-7"
    >
      {loading ? (
        <Skeleton className="h-11 w-14 sm:h-14" />
      ) : (
        <span className="tabular text-[44px] font-semibold leading-none tracking-[-0.04em] text-fg transition-colors group-hover:text-accent sm:text-[56px]">
          {value}
        </span>
      )}
      <span className="label flex items-center justify-between gap-2">
        {label}
        <ArrowRight
          className="size-3.5 opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100"
          aria-hidden="true"
        />
      </span>
    </Link>
  );
}

function Step({
  n,
  done,
  title,
  children,
}: {
  n: number;
  done: boolean;
  title: string;
  children?: ReactNode;
}) {
  return (
    <li className="flex flex-wrap items-center gap-3 py-3">
      <span
        className={cn(
          "flex size-6 shrink-0 items-center justify-center rounded-full text-caption",
          done ? "bg-success/12 text-success" : "border border-border-strong text-fg-muted",
        )}
      >
        {done ? <Check className="size-3.5" aria-label="Done" /> : n}
      </span>
      <span className={cn("flex-1 text-body", done ? "text-fg-muted" : "text-fg")}>{title}</span>
      {children}
    </li>
  );
}

export function OverviewPage() {
  const { me, can } = useCurrentSession();
  const uploads = useUploads();
  const ask = useAsk();
  const summary = useDocumentSummary();
  const canReview = can("tenant:update");
  const canAudit = can("audit:read");
  const flagged = useFlaggedCount();
  const activity = useRecentActivity(canAudit);
  const base = `/w/${me.tenant.slug}`;

  const docs = summary.data?.items ?? [];
  const now = Date.now();
  const bound = summary.data && !summary.data.complete ? "≥ " : "";
  const count = (test: (doc: DocumentOut) => boolean) => `${bound}${docs.filter(test).length}`;
  const ready = docs.filter((d) => d.ingestion?.status === "ready").length;
  const empty = summary.data !== undefined && docs.length === 0;
  const gettingStarted = summary.data !== undefined && ready === 0;
  const loading = summary.isPending;

  return (
    <div className="flex flex-col gap-10">
      <div className="flex flex-wrap items-end justify-between gap-x-8 gap-y-5">
        <p className="max-w-[46ch] text-lead text-fg-muted">
          <span className="text-fg">{me.tenant.name}</span> · your role:{" "}
          <span className="text-fg">{me.role}</span>
        </p>
        <div className="flex flex-wrap gap-2">
          {uploads.allowed ? (
            <Button
              // Keyed by variant: when the first load shows the workspace is empty, a new
              // button is mounted in its final colours instead of animating from the secondary
              // style (a visible flash, and unreadable text halfway through).
              key={empty ? "primary" : "secondary"}
              variant={empty ? "primary" : "secondary"}
              onClick={() => uploads.openDialog()}
            >
              <Upload aria-hidden="true" />
              Upload documents
            </Button>
          ) : null}
          {can("members:manage") ? (
            <Link
              to={`${base}/settings/members`}
              className={buttonVariants({ variant: "secondary" })}
            >
              <UserPlus aria-hidden="true" />
              Invite people
            </Link>
          ) : null}
          {!empty ? (
            <Link to={`${base}/ask`} className={buttonVariants({ variant: "primary" })}>
              <MessageSquareText aria-hidden="true" />
              Ask a question
            </Link>
          ) : null}
        </div>
      </div>

      {summary.isError && !summary.data ? (
        <ErrorState
          title="Couldn't load this workspace's documents"
          error={summary.error}
          onRetry={() => void summary.refetch()}
        />
      ) : (
        <>
          {gettingStarted ? (
            <Card title="Get started">
              <ol>
                <Step n={1} done={docs.length > 0} title="Upload your first document">
                  {docs.length === 0 ? (
                    uploads.allowed ? (
                      <Button variant="primary" onClick={() => uploads.openDialog()}>
                        Upload documents
                      </Button>
                    ) : (
                      <span className="text-small text-fg-muted">Ask a member to upload</span>
                    )
                  ) : null}
                </Step>
                <Step n={2} done={false} title="Wait for processing">
                  <span className="text-small text-fg-muted">
                    {docs.some((d) => isActive(d, now))
                      ? "Processing…"
                      : docs.length > 0
                        ? "No document is ready yet"
                        : "Ticks when a document is Ready"}
                  </span>
                </Step>
                <Step n={3} done={false} title="Ask a question about it">
                  <span className="text-small text-fg-muted">
                    Available once a document is ready
                  </span>
                </Step>
              </ol>
            </Card>
          ) : null}

          {!empty ? (
            <section
              aria-label="Knowledge Base status"
              className="grid grid-cols-2 border-y border-border sm:divide-x sm:divide-border lg:grid-cols-4"
            >
              <Tile
                label="Ready"
                loading={loading}
                value={count((d) => d.ingestion?.status === "ready")}
                to={`${base}/knowledge?status=ready`}
              />
              <Tile
                label="Processing"
                loading={loading}
                value={count(
                  (d) => d.ingestion?.status === "pending" || d.ingestion?.status === "processing",
                )}
                to={`${base}/knowledge`}
              />
              <Tile
                label="Failed"
                loading={loading}
                value={count((d) => d.ingestion?.status === "failed")}
                to={`${base}/knowledge?status=failed`}
              />
              <Tile
                label="Needs review"
                loading={flagged.count === null}
                value={`${flagged.more ? "≥ " : ""}${flagged.count ?? 0}`}
                to={canReview ? `${base}/knowledge/review` : `${base}/knowledge?trust=flagged`}
              />
            </section>
          ) : null}
          {bound ? (
            <p className="-mt-3 text-small text-fg-muted">
              Counts cover the {docs.length} newest documents; this workspace has more.
            </p>
          ) : null}

          <div
            className={cn(
              "grid items-start gap-x-16 gap-y-10",
              canAudit && "lg:grid-cols-[3fr_2fr]",
            )}
          >
            {!empty ? (
              <Card
                title="Recent documents"
                action={
                  <Link
                    to={`${base}/knowledge`}
                    className="rounded text-small text-fg-muted hover:text-fg"
                  >
                    View all
                  </Link>
                }
              >
                {loading ? (
                  <LoadingRegion label="Loading recent documents">
                    <div className="flex flex-col gap-3 p-4">
                      <Skeleton className="h-4 w-2/3" />
                      <Skeleton className="h-4 w-1/2" />
                      <Skeleton className="h-4 w-3/5" />
                    </div>
                  </LoadingRegion>
                ) : (
                  <ul>
                    {docs.slice(0, 5).map((doc) => (
                      <li
                        key={doc.id}
                        className="flex h-12 items-center gap-3 border-b border-border"
                      >
                        <FileText className="size-4 shrink-0 text-fg-subtle" aria-hidden="true" />
                        <Link
                          to={`${base}/knowledge/${doc.id}`}
                          className="min-w-0 flex-1 truncate rounded text-body text-fg hover:underline"
                        >
                          {doc.filename}
                        </Link>
                        <IngestionStatusLabel doc={doc} />
                        <span className="hidden sm:inline">
                          <TrustBadge doc={doc} />
                        </span>
                        <time
                          dateTime={doc.created_at}
                          className="hidden w-20 text-right text-small text-fg-muted md:inline"
                        >
                          {relativeTime(doc.created_at)}
                        </time>
                      </li>
                    ))}
                  </ul>
                )}
              </Card>
            ) : null}

            {canAudit ? (
              <Card
                title="Recent activity"
                action={
                  <Link
                    to={`${base}/activity`}
                    className="rounded text-small text-fg-muted hover:text-fg"
                  >
                    Activity
                  </Link>
                }
              >
                {activity.isPending ? (
                  <LoadingRegion label="Loading recent activity">
                    <div className="flex flex-col gap-3 p-4">
                      <Skeleton className="h-4 w-3/4" />
                      <Skeleton className="h-4 w-2/3" />
                    </div>
                  </LoadingRegion>
                ) : activity.isError ? (
                  <div className="p-3">
                    <ErrorState
                      title="Couldn't load activity"
                      error={activity.error}
                      onRetry={() => void activity.refetch()}
                    />
                  </div>
                ) : activity.data.items.length === 0 ? (
                  <p className="p-4 text-body text-fg-muted">No activity recorded yet.</p>
                ) : (
                  <ul>
                    {activity.data.items.map((entry) => (
                      <li
                        key={entry.id}
                        className="flex min-h-12 items-center justify-between gap-3 border-b border-border py-2"
                      >
                        <span className="min-w-0 text-body text-fg">
                          {activityText(entry, me.user.id)}
                          {entry.outcome !== "success" ? (
                            <span className="text-fg-muted"> · {entry.outcome}</span>
                          ) : null}
                        </span>
                        <time
                          dateTime={entry.created_at}
                          className="shrink-0 text-small text-fg-muted"
                        >
                          {relativeTime(entry.created_at)}
                        </time>
                      </li>
                    ))}
                  </ul>
                )}
              </Card>
            ) : null}
          </div>
        </>
      )}

      <OperationsBand />

      {ask.turns.length > 0 ? (
        <Card
          title="Recent questions (this session)"
          action={
            <Link to={`${base}/ask`} className="rounded text-small text-fg-muted hover:text-fg">
              Ask
            </Link>
          }
        >
          <ul>
            {[...ask.turns]
              .reverse()
              .slice(0, 5)
              .map((turn) => (
                <li
                  key={turn.id}
                  className="flex min-h-12 items-center justify-between gap-3 border-b border-border py-2"
                >
                  <Link
                    to={`${base}/ask`}
                    state={{ turnId: turn.id }}
                    className="min-w-0 flex-1 truncate rounded text-body text-fg hover:underline"
                  >
                    {turn.question}
                  </Link>
                  <span className="shrink-0 text-small text-fg-muted">{turnSummary(turn)}</span>
                </li>
              ))}
          </ul>
          <p className="py-3 text-small text-fg-muted">
            Kept in this browser tab only. Cleared on reload, sign-out or workspace change.
          </p>
        </Card>
      ) : null}
    </div>
  );
}
