/**
 * One tool-call approval request (ApprovalOut): what will be called, where, with which arguments,
 * and until when it can be decided. Approve / Reject only for `approvals:decide`; the backend
 * also refuses a decision by the run's own creator (409/403), which is shown as returned.
 */
import { Check, ShieldAlert, X } from "lucide-react";
import { useId, useRef, useState } from "react";
import { Link } from "react-router";
import type { ApprovalOut } from "@/api/types";
import { errorMessage } from "@/api/errors";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { cn } from "@/lib/cn";
import { absoluteTime, relativeTime } from "@/lib/format";
import { approvalOutcome } from "./presentation";
import { useDecideApproval } from "./queries";

const STATUS_TONE = {
  pending: "warning",
  approved: "success",
  rejected: "danger",
  expired: "neutral",
  cancelled: "neutral",
} as const;

export function ApprovalCard({
  approval,
  showRun = true,
  className,
}: {
  approval: ApprovalOut;
  showRun?: boolean;
  className?: string;
}) {
  const { me, can } = useCurrentSession();
  const decide = useDecideApproval();
  const toast = useToast();
  const [note, setNote] = useState("");
  // Synchronous in-flight guard: a double click fires twice before `isPending` re-renders, and
  // the second decision would come back as approval_already_decided (found on the real stack).
  const inFlight = useRef(false);
  const noteId = useId();
  const pending = approval.status === "pending";
  const expired = pending && Date.parse(approval.expires_at) <= Date.now();
  // approvals/service.py refuses a decision on your own request (approval_self_decision).
  const ownRequest = approval.requested_by === me.user.id;
  const canDecide = can("approvals:decide") && pending && !expired && !ownRequest;
  const args = approval.arguments;
  const tone = STATUS_TONE[approval.status as keyof typeof STATUS_TONE] ?? "neutral";
  const outcome = approvalOutcome(approval);

  const submit = (decision: "approve" | "reject") => {
    if (inFlight.current || decide.isPending) return;
    inFlight.current = true;
    decide.mutate(
      { id: approval.id, decision, note },
      {
        onSuccess: () =>
          toast({
            tone: "success",
            title: decision === "approve" ? "Tool call approved" : "Tool call rejected",
            description:
              decision === "approve"
                ? "The run continues on the agent worker."
                : "The run will continue without this call.",
          }),
        onError: (error) =>
          toast({ tone: "error", title: "Decision not saved", description: errorMessage(error) }),
        onSettled: () => {
          inFlight.current = false;
        },
      },
    );
  };

  return (
    <article
      aria-label={`Approval for ${approval.tool}`}
      className={cn(
        "nx-card relative min-w-0 overflow-hidden rounded-lg border border-border",
        pending && !expired && "nx-card-attention",
        className,
      )}
    >
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-border px-5 py-4">
        <div className="flex min-w-0 items-start gap-3">
          <span className="mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md border border-warning/30 bg-warning/10 text-warning">
            <ShieldAlert className="size-4" aria-hidden="true" />
          </span>
          <div className="min-w-0">
            <p className="label">Tool call · {approval.server}</p>
            <h3 className="mt-1 truncate font-mono text-[15px] text-fg">{approval.server_tool}</h3>
            <p className="mt-1 text-small text-fg-muted">
              Requested by agent <span className="text-fg">{approval.agent_name}</span>{" "}
              <time dateTime={approval.requested_at} title={absoluteTime(approval.requested_at)}>
                {relativeTime(approval.requested_at)}
              </time>
            </p>
          </div>
        </div>
        <Badge tone={expired ? "neutral" : tone}>{expired ? "expired" : approval.status}</Badge>
      </header>

      <div className="grid grid-cols-[minmax(0,1fr)] gap-4 px-5 py-4">
        {showRun ? (
          <div>
            <p className="label">Run input</p>
            <p className="mt-1 line-clamp-2 text-body text-fg">{approval.run_input}</p>
            <Link
              to={`/w/${me.tenant.slug}/agents/runs/${approval.run_id}`}
              className="mt-1 inline-block text-small text-accent hover:text-accent-hover"
            >
              Open the run
            </Link>
          </div>
        ) : null}
        <div>
          <p className="label">Arguments</p>
          {args === null ? (
            <p className="mt-1 text-small text-fg-muted">
              Hidden: the arguments are no longer stored (sha256{" "}
              <span className="font-mono">{approval.arguments_sha256.slice(0, 12)}…</span>).
            </p>
          ) : (
            // Scrolls when the arguments are long, so it must be reachable by keyboard (M6).
            <pre
              // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scrollable region must be focusable (WCAG 2.1.1)
              tabIndex={0}
              role="region"
              aria-label={`Arguments for ${approval.tool}`}
              className="mt-1 max-h-48 overflow-auto rounded-md border border-border bg-bg/60 p-3 font-mono text-mono text-fg"
            >
              {JSON.stringify(args, null, 2)}
            </pre>
          )}
        </div>
        <dl className="grid grid-cols-2 gap-3 text-small sm:grid-cols-3">
          <div>
            <dt className="label">Expires</dt>
            <dd className="mt-1 text-fg" title={absoluteTime(approval.expires_at)}>
              {relativeTime(approval.expires_at)}
            </dd>
          </div>
          {approval.decided_at ? (
            <div>
              <dt className="label">Decided</dt>
              <dd className="mt-1 text-fg" title={absoluteTime(approval.decided_at)}>
                {relativeTime(approval.decided_at)}
              </dd>
            </div>
          ) : null}
          {outcome ? (
            <div className="col-span-full">
              <dt className="label">Outcome</dt>
              <dd className="mt-1 flex flex-wrap items-center gap-2 text-fg">
                <Badge tone={outcome.tone}>{outcome.label}</Badge>
                {outcome.detail ? (
                  <span className="text-small text-fg-muted">{outcome.detail}</span>
                ) : null}
              </dd>
            </div>
          ) : null}
          {approval.note ? (
            <div className="col-span-full">
              <dt className="label">Note</dt>
              <dd className="mt-1 text-fg">{approval.note}</dd>
            </div>
          ) : null}
        </dl>
      </div>

      {canDecide ? (
        <footer className="flex flex-col gap-3 border-t border-border bg-surface/60 px-5 py-4 sm:flex-row sm:items-end">
          <div className="flex-1">
            <label htmlFor={noteId} className="label">
              Note (optional)
            </label>
            <input
              id={noteId}
              value={note}
              maxLength={1000}
              onChange={(e) => setNote(e.target.value)}
              placeholder="Why you decided this"
              className="mt-1 h-8 w-full rounded-md border border-border-strong/60 bg-surface px-2.5 text-body text-fg placeholder:text-fg-subtle focus:border-accent focus:outline-none"
            />
          </div>
          <div className="flex gap-2">
            <Button
              variant="secondary"
              loading={decide.isPending && decide.variables?.decision === "reject"}
              disabled={decide.isPending}
              onClick={() => submit("reject")}
            >
              <X aria-hidden="true" />
              Reject
            </Button>
            <Button
              variant="primary"
              loading={decide.isPending && decide.variables?.decision === "approve"}
              disabled={decide.isPending}
              onClick={() => submit("approve")}
            >
              <Check aria-hidden="true" />
              Approve
            </Button>
          </div>
        </footer>
      ) : pending && !expired ? (
        <footer className="border-t border-border px-5 py-3 text-small text-fg-muted">
          {ownRequest
            ? "This request comes from your own run, so another approver has to decide it."
            : "Someone with approval rights in this workspace has to decide this call."}
        </footer>
      ) : null}
    </article>
  );
}
