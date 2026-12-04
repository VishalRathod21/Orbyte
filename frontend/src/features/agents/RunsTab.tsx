/**
 * Agent runs, newest first (GET /v1/agent-runs, cursor pages). Members see their own runs;
 * people with `agents:manage` see every run (the backend decides). The list refreshes while a
 * run on the first page is still active.
 */
import { Bot, ChevronRight, Wrench } from "lucide-react";
import { Link } from "react-router";
import type { AgentRunOut } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button, buttonVariants } from "@/components/ui/button";
import { EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { absoluteTime, plural, relativeTime } from "@/lib/format";
import { elapsedMs, errorText, formatDuration } from "./presentation";
import { useAgentRuns, useAgents } from "./queries";
import { RunStatusPill } from "./RunStatus";

export function RunRow({
  run,
  agentName,
  slug,
}: {
  run: AgentRunOut;
  agentName: string | undefined;
  slug: string;
}) {
  const duration = formatDuration(elapsedMs(run.started_at, run.finished_at));
  const problem = errorText(run.error_code);
  return (
    <li>
      <Link
        to={`/w/${slug}/agents/runs/${run.id}`}
        className="group grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-6 gap-y-1 border-b border-border py-4 transition-colors hover:bg-surface/50 sm:px-2 md:grid-cols-[minmax(0,1fr)_150px_170px_110px_20px]"
      >
        <span className="min-w-0">
          <span className="block truncate text-body font-medium text-fg group-hover:text-accent">
            {run.input}
          </span>
          <span className="mt-0.5 block truncate text-small text-fg-muted">
            {agentName ?? "Agent"} · v{run.agent_version}
            {problem ? <span className="text-danger"> · {problem}</span> : null}
          </span>
        </span>
        <span className="justify-self-end md:justify-self-start">
          <RunStatusPill status={run.status} />
        </span>
        <span className="hidden items-center gap-4 text-small text-fg-muted md:flex">
          <span className="tabular">{plural(run.step_count, "step")}</span>
          <span className="tabular inline-flex items-center gap-1">
            <Wrench className="size-3.5" aria-hidden="true" />
            {run.tool_calls}
            <span className="sr-only"> tool calls</span>
          </span>
          {duration ? <span className="tabular">{duration}</span> : null}
        </span>
        <time
          dateTime={run.created_at}
          title={absoluteTime(run.created_at)}
          className="hidden text-small text-fg-muted md:block"
        >
          {relativeTime(run.created_at)}
        </time>
        <ChevronRight
          className="hidden size-4 text-fg-subtle transition-transform group-hover:translate-x-0.5 md:block"
          aria-hidden="true"
        />
      </Link>
    </li>
  );
}

export function RunsTab() {
  const { me } = useCurrentSession();
  const runs = useAgentRuns();
  const agents = useAgents();
  const names = new Map(agents.data?.items.map((a) => [a.id, a.name]));
  const items = runs.data?.pages.flatMap((p) => p.items) ?? [];

  if (runs.isPending) {
    return (
      <LoadingRegion label="Loading runs">
        <div className="flex flex-col">
          {Array.from({ length: 5 }, (_, i) => (
            <div key={i} className="flex items-center gap-6 border-b border-border py-4">
              <Skeleton className="h-4 flex-1" />
              <Skeleton className="h-6 w-28 rounded-full" />
              <Skeleton className="h-4 w-24" />
            </div>
          ))}
        </div>
      </LoadingRegion>
    );
  }
  if (runs.isError) {
    return (
      <ErrorState
        title="Couldn't load runs"
        error={runs.error}
        onRetry={() => void runs.refetch()}
      />
    );
  }
  if (items.length === 0) {
    return (
      <EmptyState
        icon={<Bot />}
        title="No agent runs yet"
        body="Start a run from one of this workspace's agents. Its steps, tool calls and answer will appear here."
        primary={
          <Link
            to={`/w/${me.tenant.slug}/agents/definitions`}
            className={buttonVariants({ variant: "primary" })}
          >
            View agents
          </Link>
        }
      />
    );
  }
  return (
    <section aria-label="Agent runs">
      <div className="label hidden grid-cols-[minmax(0,1fr)_150px_170px_110px_20px] gap-x-6 border-b border-border pb-2 sm:px-2 md:grid">
        <span>Input</span>
        <span>Status</span>
        <span>Work</span>
        <span>Started</span>
        <span />
      </div>
      <ul>
        {items.map((run) => (
          <RunRow
            key={run.id}
            run={run}
            agentName={names.get(run.agent_id)}
            slug={me.tenant.slug}
          />
        ))}
      </ul>
      {runs.hasNextPage ? (
        <div className="mt-4 flex justify-center">
          <Button loading={runs.isFetchingNextPage} onClick={() => void runs.fetchNextPage()}>
            Load more runs
          </Button>
        </div>
      ) : null}
    </section>
  );
}
