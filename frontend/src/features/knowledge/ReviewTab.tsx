/**
 * D4 Review queue (`tenant:update`: owners and admins, user sessions only; the route is also
 * permission-gated and the backend decides). Lists come from the server-side trust filter:
 * `GET /v1/documents?trust=flagged|quarantined`. Decisions go through the confirmation dialogs
 * in useDocumentActions and only where the backend's state machine allows them.
 */
import { RefreshCw, ShieldCheck } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import type { DocumentOut } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { isTypingTarget } from "@/app/shell/useGlobalShortcuts";
import { Button } from "@/components/ui/button";
import { EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { plural, relativeTime } from "@/lib/format";
import { BulkReindexDialog } from "./BulkReindexDialog";
import { flatten, useDocumentList } from "./queries";
import { TrustBadge } from "./status";
import { useDocumentActions } from "./useDocumentActions";

type Queue = "flagged" | "quarantined";

function findings(doc: DocumentOut): string {
  const trust = doc.trust;
  if (!trust) return "Not screened";
  return `${plural(trust.instruction_findings, "instruction-like sentence")} in ${plural(trust.flagged_chunks, "chunk")}${trust.superseded ? " · marked superseded" : ""}`;
}

export function ReviewTab() {
  const { me } = useCurrentSession();
  const [params, setParams] = useSearchParams();
  const queue: Queue = params.get("queue") === "quarantined" ? "quarantined" : "flagged";
  const list = useDocumentList(queue);
  const docs = useMemo(() => flatten(list.data), [list.data]);
  const actions = useDocumentActions();
  const [selected, setSelected] = useState(0);
  const [bulkOpen, setBulkOpen] = useState(false);
  const base = `/w/${me.tenant.slug}/knowledge`;
  const index = Math.min(selected, Math.max(0, docs.length - 1));

  // J/K move, A approves, Q quarantines (each opens its confirmation). Paused while typing or
  // while a dialog or menu is open.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // defaultPrevented: the shell already used this key (e.g. the "a" of "g a").
      if (event.defaultPrevented) return;
      if (event.metaKey || event.ctrlKey || event.altKey || isTypingTarget(event.target)) return;
      if (document.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"]')) return;
      const doc = docs[index];
      const key = event.key.toLowerCase();
      if (key === "j") setSelected(Math.min(index + 1, docs.length - 1));
      else if (key === "k") setSelected(Math.max(index - 1, 0));
      else if (key === "a" && doc) actions.requestTrust(doc, "approve");
      else if (key === "q" && doc) actions.requestTrust(doc, "quarantine");
      else return;
      event.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [docs, index, actions]);

  const subTab = (value: Queue, label: string) => (
    <button
      type="button"
      role="tab"
      aria-selected={queue === value}
      onClick={() => {
        setSelected(0);
        setParams(value === "flagged" ? {} : { queue: value }, { replace: true });
      }}
      className={cn(
        "h-8 rounded-md px-3 text-body",
        queue === value ? "bg-surface-hover font-medium text-fg" : "text-fg-muted hover:text-fg",
      )}
    >
      {label}
    </button>
  );

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div role="tablist" aria-label="Review queues" className="flex gap-1">
          {subTab("flagged", "Flagged")}
          {subTab("quarantined", "Quarantined")}
        </div>
        <Button variant="secondary" onClick={() => setBulkOpen(true)}>
          <RefreshCw aria-hidden="true" />
          Re-index workspace…
        </Button>
      </div>

      {list.isPending ? (
        <LoadingRegion label="Loading the review queue">
          <div className="flex flex-col gap-2">
            {Array.from({ length: 3 }, (_, i) => (
              <Skeleton key={i} className="h-16 w-full" />
            ))}
          </div>
        </LoadingRegion>
      ) : list.isError && !list.data ? (
        <ErrorState
          title="Couldn't load the review queue"
          error={list.error}
          onRetry={() => void list.refetch()}
        />
      ) : docs.length === 0 ? (
        <div className="border-y border-border">
          <EmptyState
            icon={<ShieldCheck />}
            title={queue === "flagged" ? "Nothing to review" : "Nothing in quarantine"}
            body={
              queue === "flagged"
                ? "New uploads that contain instruction-like text appear here."
                : "Documents you quarantine are excluded from answers and listed here."
            }
          />
        </div>
      ) : (
        <>
          <ul
            aria-label={queue === "flagged" ? "Flagged documents" : "Quarantined documents"}
            className="flex flex-col gap-2"
          >
            {docs.map((doc, i) => {
              const can = actions.available(doc);
              const busy = actions.busy.has(doc.id);
              return (
                <li
                  key={doc.id}
                  aria-current={i === index ? "true" : undefined}
                  className={cn(
                    "flex flex-wrap items-center gap-x-4 gap-y-2 border-l-2 py-3 pl-4",
                    i === index ? "border-border-strong" : "border-border",
                  )}
                >
                  <div className="min-w-0 flex-1 basis-64">
                    <div className="flex items-center gap-2">
                      <Link
                        to={`${base}/${doc.id}`}
                        className="truncate rounded text-body font-medium text-fg hover:underline"
                      >
                        {doc.filename}
                      </Link>
                      <TrustBadge doc={doc} />
                    </div>
                    <p className="mt-0.5 text-small text-fg-muted">{findings(doc)}</p>
                  </div>
                  <p className="text-small text-fg-muted">
                    Uploaded <time dateTime={doc.created_at}>{relativeTime(doc.created_at)}</time>
                  </p>
                  <div className="flex gap-2">
                    {can.approve ? (
                      <Button
                        variant="secondary"
                        disabled={busy}
                        aria-label={`Approve ${doc.filename}`}
                        onClick={() => actions.requestTrust(doc, "approve")}
                      >
                        Approve
                      </Button>
                    ) : null}
                    {can.quarantine ? (
                      <Button
                        variant="danger"
                        disabled={busy}
                        aria-label={`Quarantine ${doc.filename}`}
                        onClick={() => actions.requestTrust(doc, "quarantine")}
                      >
                        Quarantine
                      </Button>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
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
          <p className="text-small text-fg-muted">
            Keyboard: <kbd className="font-mono">J</kbd>/<kbd className="font-mono">K</kbd> move ·{" "}
            <kbd className="font-mono">A</kbd> approve
            {queue === "flagged" ? (
              <>
                {" "}
                · <kbd className="font-mono">Q</kbd> quarantine
              </>
            ) : null}
          </p>
        </>
      )}
      {actions.dialogs}
      <BulkReindexDialog open={bulkOpen} onOpenChange={setBulkOpen} />
    </div>
  );
}
