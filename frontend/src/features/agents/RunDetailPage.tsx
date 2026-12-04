/**
 * One agent run: the stage rail, the execution timeline (GET /v1/agent-runs/{id}/events), the
 * stored result, and — while it waits — the approval request that blocks it.
 *
 * Everything shown is what the API returned. While the run is active the timeline is polled every
 * few seconds (queries.ts) and the page says so; once it has finished, polling stops.
 */
import {
  AlertTriangle,
  ArrowLeft,
  Bot,
  CircleCheck,
  CircleDot,
  CircleHelp,
  CircleSlash,
  FileText,
  Flag,
  Footprints,
  Hourglass,
  Play,
  Search,
  ShieldAlert,
  Wrench,
} from "lucide-react";
import type { ComponentType } from "react";
import { useRef, useState } from "react";
import { Link, useParams } from "react-router";
import type { AgentRunEvent, ApprovalOut } from "@/api/types";
import { errorMessage, isApiError } from "@/api/errors";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Badge, EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { cn } from "@/lib/cn";
import { sourceState } from "@/lib/evidence";
import { absoluteTime, plural, relativeTime } from "@/lib/format";
import { parseAnswer, type Inline } from "@/features/ask/answerText";
import { ApprovalCard } from "./ApprovalCard";
import {
  answerStatusText,
  approvalOutcome,
  describeEvent,
  elapsedMs,
  errorText,
  formatDuration,
  isActive,
  readOutput,
  runStages,
  type EventKind,
} from "./presentation";
import {
  RUN_POLL_MS,
  useAgents,
  useApprovals,
  useCancelRun,
  useRunApprovals,
  useRunTimeline,
} from "./queries";
import { RunStatusPill, StageRail } from "./RunStatus";

const ICONS: Record<EventKind, ComponentType<{ className?: string }>> = {
  start: Play,
  step: Footprints,
  search: Search,
  tool: Wrench,
  refused: CircleSlash,
  unknown: CircleHelp,
  approval: ShieldAlert,
  answer: CircleCheck,
  finish: Flag,
  warning: AlertTriangle,
  other: CircleDot,
};

const TONE_RING = {
  success: "border-success/40 text-success",
  warning: "border-warning/40 text-warning",
  danger: "border-danger/40 text-danger",
  info: "border-info/40 text-info",
  neutral: "border-border-strong/50 text-fg-muted",
} as const;

function Timeline({
  events,
  startedAt,
  live,
}: {
  events: AgentRunEvent[];
  startedAt: string | null;
  live: boolean;
}) {
  const origin = startedAt
    ? Date.parse(startedAt)
    : events[0]
      ? Date.parse(events[0].created_at)
      : null;
  return (
    <ol aria-label="Execution timeline" className="nx-timeline relative">
      {events.map((event) => {
        const view = describeEvent(event);
        const Icon = ICONS[view.kind];
        const offset = origin !== null ? Date.parse(event.created_at) - origin : null;
        return (
          <li
            key={event.seq}
            className="nx-timeline-item relative grid grid-cols-[28px_minmax(0,1fr)_auto] gap-x-4 pb-5"
          >
            <span
              className={cn(
                "relative z-[1] flex size-7 items-center justify-center rounded-full border bg-bg",
                TONE_RING[view.tone],
              )}
            >
              <Icon className="size-3.5" aria-hidden="true" />
            </span>
            <div className="min-w-0 pt-0.5">
              <p className="text-body font-medium text-fg">{view.title}</p>
              {view.detail ? (
                <p className="mt-0.5 text-small text-fg-muted">{view.detail}</p>
              ) : null}
            </div>
            <span className="pt-1 text-right font-mono text-caption text-fg-subtle">
              <span className="sr-only">Event {event.seq}, </span>
              {offset !== null && offset >= 0 ? `+${formatDuration(offset)}` : null}
              <span className="block" title={absoluteTime(event.created_at)}>
                #{event.seq}
              </span>
            </span>
          </li>
        );
      })}
      {live ? (
        <li className="relative grid grid-cols-[28px_minmax(0,1fr)] gap-x-4" aria-live="polite">
          <span className="relative z-[1] flex size-7 items-center justify-center rounded-full border border-dashed border-border-strong/60 bg-bg">
            <span
              className="nx-live-dot is-live size-1.5 rounded-full bg-info"
              aria-hidden="true"
            />
          </span>
          <p className="pt-1 text-small text-fg-muted">
            Waiting for the next event · refreshing every {RUN_POLL_MS / 1000} s
          </p>
        </li>
      ) : null}
    </ol>
  );
}

function InlineText({ inlines }: { inlines: Inline[] }) {
  return (
    <>
      {inlines.map((part, i) =>
        part.type === "citation" ? (
          <span
            key={i}
            className="mx-0.5 inline-flex h-5 items-center rounded border border-accent/50 px-1 align-[2px] font-mono text-caption text-accent"
          >
            {part.label}
          </span>
        ) : (
          <span
            key={i}
            className={
              part.unsupported
                ? "underline decoration-warning decoration-dotted underline-offset-4"
                : undefined
            }
          >
            {part.text}
          </span>
        ),
      )}
    </>
  );
}

function AnswerText({
  text,
  labels,
  unsupported,
}: {
  text: string;
  labels: string[];
  unsupported: string[];
}) {
  const blocks = parseAnswer(text, labels, unsupported);
  return (
    <div className="flex flex-col gap-3 text-answer text-fg">
      {blocks.map((block, i) =>
        block.type === "paragraph" ? (
          <p key={i}>
            <InlineText inlines={block.inlines} />
          </p>
        ) : block.ordered ? (
          <ol key={i} className="list-decimal pl-6">
            {block.items.map((item, j) => (
              <li key={j}>
                <InlineText inlines={item} />
              </li>
            ))}
          </ol>
        ) : (
          <ul key={i} className="list-disc pl-6">
            {block.items.map((item, j) => (
              <li key={j}>
                <InlineText inlines={item} />
              </li>
            ))}
          </ul>
        ),
      )}
    </div>
  );
}

/** A source that still exists links to its document; one that doesn't is shown, not linked. */
function SourceLink({
  to,
  state,
  className,
  children,
}: {
  to: string;
  state: ReturnType<typeof sourceState>;
  className: string;
  children: React.ReactNode;
}) {
  if (!state.available) {
    return <div className={cn(className, "opacity-80")}>{children}</div>;
  }
  return (
    <Link to={to} className={cn(className, "hover:bg-surface-hover")}>
      {children}
    </Link>
  );
}

function ResultPanel({ output, slug }: { output: ReturnType<typeof readOutput>; slug: string }) {
  if (!output) return null;
  const cited = output.citations.filter((c) => c.cited);
  const others = output.citations.filter((c) => !c.cited);
  // An answer citing no document is not grounded evidence (a tool's output is never a source).
  const uncited = output.status === "answered" && cited.length === 0;
  return (
    <section aria-labelledby="run-result" className="nx-card rounded-lg border border-border">
      <header className="flex items-center justify-between gap-3 border-b border-border px-5 py-3">
        <h2 id="run-result" className="label">
          Result
        </h2>
        <span className="text-small text-fg-muted">{answerStatusText(output.status)}</span>
      </header>
      <div className="flex flex-col gap-5 px-5 py-5">
        {uncited ? (
          <p
            role="note"
            className="rounded-md border-l-[3px] border-warning bg-warning/5 px-4 py-3 text-small text-fg"
          >
            This answer cites no document. Tool results are not sources and can't be verified here;
            the timeline shows what the agent did.
          </p>
        ) : null}
        {output.answer ? (
          <AnswerText
            text={output.answer}
            labels={output.citations.map((c) => c.label).filter(Boolean)}
            unsupported={output.unsupported}
          />
        ) : (
          <p className="text-body text-fg-muted">The run finished without an answer text.</p>
        )}
        {output.unsupported.length ? (
          <div className="rounded-md border-l-[3px] border-warning bg-warning/5 px-4 py-3">
            <p className="text-small font-medium text-fg">Not supported by the sources</p>
            <ul className="mt-1 list-disc pl-5 text-small text-fg-muted">
              {output.unsupported.map((s) => (
                <li key={s}>{s}</li>
              ))}
            </ul>
          </div>
        ) : null}
        {output.redacted.length ? (
          <p className="text-small text-fg-muted">
            Removed from the stored answer: {output.redacted.join(", ")}.
          </p>
        ) : null}
        {output.citations.length ? (
          <div>
            <p className="label">
              Sources · {cited.length} cited of {output.citations.length}
            </p>
            <ul className="mt-2 grid gap-2 sm:grid-cols-2">
              {[...cited, ...others].map((c) => (
                <li key={`${c.label}-${c.documentId}-${c.chunkIndex}`}>
                  <SourceLink
                    to={`/w/${slug}/knowledge/${c.documentId}`}
                    state={sourceState(c.availability)}
                    className={cn(
                      "flex items-start gap-3 rounded-md border px-3 py-2.5 transition-colors",
                      c.cited ? "border-accent/40" : "border-border",
                    )}
                  >
                    <FileText
                      className="mt-0.5 size-4 shrink-0 text-fg-subtle"
                      aria-hidden="true"
                    />
                    <span className="min-w-0">
                      <span className="flex items-center gap-2">
                        {c.label ? (
                          <span className="rounded border border-accent/40 px-1 font-mono text-caption text-accent">
                            {c.label}
                          </span>
                        ) : null}
                        <span className="truncate text-small font-medium text-fg">
                          {c.filename}
                        </span>
                      </span>
                      <span className="mt-0.5 block text-caption text-fg-subtle">
                        {c.chunkIndex !== null ? `Passage ${c.chunkIndex + 1}` : "Passage"}
                        {c.score !== null ? ` · ${c.score.toFixed(2)}` : ""}
                        {c.cited ? "" : " · retrieved, not cited"}
                      </span>
                      {sourceState(c.availability).available ? null : (
                        <span className="mt-1 block text-caption text-warning">
                          {sourceState(c.availability).label}.{" "}
                          <span className="text-fg-subtle">{sourceState(c.availability).note}</span>
                        </span>
                      )}
                    </span>
                  </SourceLink>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>
    </section>
  );
}

/** The approvals a run's events name, oldest first (`approval_requested` carries the id). */
export function approvalIdsOf(events: Pick<AgentRunEvent, "type" | "payload">[]): string[] {
  const ids: string[] = [];
  for (const event of events) {
    const id = (event.payload as Record<string, unknown> | null)?.approval_id;
    if (event.type === "approval_requested" && typeof id === "string" && !ids.includes(id)) {
      ids.push(id);
    }
  }
  return ids;
}

/**
 * Each approved call of this run and what happened to it, from the approval record, which is
 * authoritative (Milestone 2.2): when an overlapping executor finished the run before the tool
 * answered, the run's history says "outcome unknown" while the approval says what happened.
 */
function ApprovedCalls({
  approvals,
  events,
}: {
  approvals: ApprovalOut[];
  events: Pick<AgentRunEvent, "type" | "payload">[];
}) {
  const shown = approvals.filter((a) => a.status === "approved");
  if (shown.length === 0) return null;
  const unknownTools = new Set(
    events
      .filter((e) => e.type === "tool_outcome_unknown")
      .map((e) => (e.payload as Record<string, unknown> | null)?.tool),
  );
  return (
    <section aria-labelledby="calls-title" className="nx-card rounded-lg border border-border">
      <h2 id="calls-title" className="label border-b border-border px-5 py-3">
        Approved tool calls
      </h2>
      <ul className="divide-y divide-border">
        {shown.map((approval) => {
          const outcome = approvalOutcome(approval);
          const settled = approval.outcome === "succeeded" || approval.outcome === "failed";
          const differs = settled && unknownTools.has(approval.tool);
          return (
            <li key={approval.id} className="px-5 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-mono text-[14px] text-fg">{approval.server_tool}</span>
                {outcome ? <Badge tone={outcome.tone}>{outcome.label}</Badge> : null}
              </div>
              {outcome?.detail ? (
                <p className="mt-1 text-small text-fg-muted">{outcome.detail}</p>
              ) : null}
              {differs ? (
                <p className="mt-1 text-small text-fg-muted">
                  The run recorded this call's outcome as unknown because it finished before the
                  tool answered. The approval record is authoritative: the call{" "}
                  {approval.outcome === "succeeded" ? "succeeded" : "failed"}.
                </p>
              ) : null}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export function RunDetailPage() {
  const { runId = "" } = useParams();
  const { me, can } = useCurrentSession();
  const timeline = useRunTimeline(runId);
  const agents = useAgents();
  const run = timeline.data?.run;
  const waiting = run?.status === "awaiting_approval";
  const approvals = useApprovals("pending", waiting && can("approvals:decide"));
  const approvalIds = approvalIdsOf(timeline.data?.events ?? []);
  const runApprovals = useRunApprovals(
    approvalIds,
    can("approvals:decide"),
    run ? isActive(run.status) : false,
  );
  const cancel = useCancelRun(runId);
  const toast = useToast();
  const [confirming, setConfirming] = useState(false);
  const cancelling = useRef(false); // one cancel request per confirmation, even on a double click
  const back = `/w/${me.tenant.slug}/agents`;

  if (timeline.isPending) {
    return (
      <LoadingRegion label="Loading run">
        <div className="flex flex-col gap-6">
          <Skeleton className="h-8 w-2/3" />
          <Skeleton className="h-16" />
          <Skeleton className="h-72" />
        </div>
      </LoadingRegion>
    );
  }
  if (timeline.isError) {
    if (isApiError(timeline.error) && timeline.error.status === 404) {
      return (
        <EmptyState
          icon={<Bot />}
          title="Run not found"
          body="It doesn't exist in this workspace, or it belongs to someone else."
          primary={
            <Link to={back} className="text-body text-accent hover:text-accent-hover">
              Back to runs
            </Link>
          }
        />
      );
    }
    return (
      <ErrorState
        title="Couldn't load this run"
        error={timeline.error}
        onRetry={() => void timeline.refetch()}
      />
    );
  }

  const data = timeline.data;
  const current = data.run;
  const events = data.events;
  const agent = agents.data?.items.find((a) => a.id === current.agent_id);
  const live = isActive(current.status);
  const duration = formatDuration(elapsedMs(current.started_at, current.finished_at));
  const output = readOutput(current.output);
  const problem = errorText(current.error_code);
  const blocking = approvals.data?.items.find((a) => a.run_id === current.id);
  const lastApprovalEvent = [...events].reverse().find((e) => e.type === "approval_requested");

  return (
    <div className="flex flex-col gap-8">
      <div className="flex flex-col gap-4">
        <Link
          to={back}
          className="inline-flex w-fit items-center gap-1.5 text-small text-fg-muted hover:text-fg"
        >
          <ArrowLeft className="size-3.5" aria-hidden="true" />
          All runs
        </Link>
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 max-w-[72ch]">
            <p className="label">
              {agent?.name ?? "Agent"} · v{current.agent_version}
            </p>
            <h2 className="mt-2 text-h1 text-fg">{current.input}</h2>
          </div>
          <div className="flex items-center gap-3">
            <span data-testid="run-status">
              <RunStatusPill status={current.status} />
            </span>
            {live && !current.cancel_requested ? (
              <Button variant="secondary" onClick={() => setConfirming(true)}>
                Cancel run
              </Button>
            ) : null}
          </div>
        </div>
        <dl className="flex flex-wrap gap-x-8 gap-y-2 border-y border-border py-3 text-small">
          <div className="flex gap-2">
            <dt className="text-fg-muted">Started</dt>
            <dd
              className="text-fg"
              title={current.started_at ? absoluteTime(current.started_at) : undefined}
            >
              {current.started_at ? relativeTime(current.started_at) : "Not yet"}
            </dd>
          </div>
          <div className="flex gap-2">
            <dt className="text-fg-muted">Duration</dt>
            <dd className="tabular text-fg">{duration ?? "—"}</dd>
          </div>
          <div className="flex gap-2">
            <dt className="text-fg-muted">Steps</dt>
            <dd className="tabular text-fg">{current.step_count}</dd>
          </div>
          <div className="flex gap-2">
            <dt className="text-fg-muted">Tool calls</dt>
            <dd className="tabular text-fg">{current.tool_calls}</dd>
          </div>
          {current.deadline_at && live ? (
            <div className="flex gap-2">
              <dt className="text-fg-muted">Deadline</dt>
              <dd className="text-fg" title={absoluteTime(current.deadline_at)}>
                {relativeTime(current.deadline_at)}
              </dd>
            </div>
          ) : null}
          {current.cancel_requested && live ? (
            <div className="flex gap-2 text-warning">
              <Hourglass className="size-4" aria-hidden="true" /> Cancelling…
            </div>
          ) : null}
        </dl>
      </div>

      <StageRail stages={runStages(current, events)} />

      {problem ? (
        <div
          role="status"
          className="flex items-start gap-3 rounded-md border-l-[3px] border-danger bg-danger/5 px-4 py-3"
        >
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-danger" aria-hidden="true" />
          <div>
            <p className="text-body font-medium text-fg">{problem}</p>
            <p className="font-mono text-caption text-fg-subtle">{current.error_code}</p>
          </div>
        </div>
      ) : null}

      {waiting ? (
        blocking ? (
          <ApprovalCard approval={blocking} showRun={false} />
        ) : (
          <div className="flex items-start gap-3 rounded-md border-l-[3px] border-warning bg-warning/5 px-4 py-3">
            <ShieldAlert className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
            <p className="text-body text-fg">
              {
                describeEvent(lastApprovalEvent ?? { type: "approval_requested", payload: {} })
                  .title
              }
              .{" "}
              <span className="text-fg-muted">
                {can("approvals:decide")
                  ? "The request is loading or was just decided."
                  : "Someone with approval rights has to decide it."}
              </span>
            </p>
          </div>
        )
      ) : null}

      <div className="grid gap-8 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
        <section aria-labelledby="timeline-title">
          <div className="mb-4 flex items-center justify-between border-b border-border pb-2">
            <h2 id="timeline-title" className="label">
              Execution timeline
            </h2>
            <span className="text-caption text-fg-subtle">{plural(events.length, "event")}</span>
          </div>
          {events.length === 0 && !live ? (
            <p className="text-body text-fg-muted">No events were recorded for this run.</p>
          ) : (
            <Timeline events={events} startedAt={current.started_at} live={live} />
          )}
        </section>
        <div className="flex flex-col gap-6">
          <ApprovedCalls
            approvals={runApprovals.flatMap((q) => (q.data ? [q.data] : []))}
            events={events}
          />
          {output ? (
            <ResultPanel output={output} slug={me.tenant.slug} />
          ) : (
            <section className="nx-card rounded-lg border border-dashed border-border px-5 py-10 text-center">
              <p className="label">Result</p>
              <p className="mt-2 text-body text-fg-muted">
                {live
                  ? "The answer appears here when the run finishes."
                  : "This run ended without a stored result."}
              </p>
            </section>
          )}
        </div>
      </div>

      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title="Cancel this run?"
        description="The agent stops at its next checkpoint. A pending approval for this run is cancelled too."
        confirmLabel="Cancel run"
        tone="danger"
        pending={cancel.isPending}
        onConfirm={() => {
          if (cancelling.current) return;
          cancelling.current = true;
          cancel.mutate(undefined, {
            onSettled: () => {
              cancelling.current = false;
            },
            onSuccess: () => {
              setConfirming(false);
              void timeline.refetch();
            },
            onError: (error) => {
              setConfirming(false);
              toast({
                tone: "error",
                title: "Run not cancelled",
                description: errorMessage(error),
              });
            },
          });
        }}
      />
    </div>
  );
}
