/**
 * Approval inbox (GET /v1/approvals, `approvals:decide`): pending requests first, then a filter
 * for every decided request. Pending requests refresh every 10 s.
 */
import { ShieldCheck } from "lucide-react";
import { useState } from "react";
import { DemoApprovalNotice } from "@/components/DemoApprovalNotice";
import { EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { ApprovalCard } from "./ApprovalCard";
import { useApprovals } from "./queries";

export function ApprovalsTab() {
  const [view, setView] = useState<"pending" | "all">("pending");
  const approvals = useApprovals(view);
  const items = approvals.data?.items ?? [];

  return (
    <section aria-label="Approvals" className="flex flex-col gap-5">
      <DemoApprovalNotice />
      <div
        className="flex items-center gap-1 self-start rounded-md border border-border p-0.5"
        role="group"
        aria-label="Show"
      >
        {(["pending", "all"] as const).map((v) => (
          <button
            key={v}
            type="button"
            aria-pressed={view === v}
            onClick={() => setView(v)}
            className={cn(
              "h-7 rounded px-3 text-small transition-colors",
              view === v ? "bg-surface-hover text-fg" : "text-fg-muted hover:text-fg",
            )}
          >
            {v === "pending" ? "Waiting" : "All requests"}
          </button>
        ))}
      </div>
      {approvals.isPending ? (
        <LoadingRegion label="Loading approvals">
          <div className="grid gap-4 lg:grid-cols-2">
            <Skeleton className="h-64" />
            <Skeleton className="h-64" />
          </div>
        </LoadingRegion>
      ) : approvals.isError ? (
        <ErrorState
          title="Couldn't load approvals"
          error={approvals.error}
          onRetry={() => void approvals.refetch()}
        />
      ) : items.length === 0 ? (
        <EmptyState
          icon={<ShieldCheck />}
          title={
            view === "pending" ? "Nothing is waiting for approval" : "No approval requests yet"
          }
          body="When an agent wants to call a tool that requires approval, the request appears here with its exact arguments."
        />
      ) : (
        <div className="grid gap-4 lg:grid-cols-2">
          {items.map((approval) => (
            <ApprovalCard key={approval.id} approval={approval} />
          ))}
        </div>
      )}
    </section>
  );
}
