/**
 * Overview, operations (design workstream): what the workspace's agents and models have been doing.
 *
 * - The band uses GET /v1/admin/overview (`tenant:update`, owners and admins): counts only, never
 *   content. Its shape is mirrored in AdminOverview (src/api/types.ts).
 * - "Recent agent runs" uses GET /v1/agent-runs (`agents:read`): the caller's own runs, or every
 *   run for `agents:manage`.
 * Each part is hidden for roles that can't read it, so nothing shows a permission error here.
 */
import { ArrowRight, Bot } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router";
import { useCurrentSession } from "@/auth/SessionProvider";
import { ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { runStatus } from "@/features/agents/presentation";
import { useAdminOverview, useAgentRuns, useAgents } from "@/features/agents/queries";
import { RunRow } from "@/features/agents/RunsTab";

const number = new Intl.NumberFormat();

const STATUS_ORDER = [
  "running",
  "awaiting_approval",
  "queued",
  "succeeded",
  "failed",
  "timed_out",
  "cancelled",
];

function Metric({
  label,
  value,
  to,
  children,
  attention = false,
}: {
  label: string;
  value: string;
  to?: string;
  children?: ReactNode;
  attention?: boolean;
}) {
  const body = (
    <>
      <span className="label flex items-center justify-between gap-2">
        {label}
        {to ? (
          <ArrowRight
            className="size-3.5 opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100"
            aria-hidden="true"
          />
        ) : null}
      </span>
      <span
        className={cn(
          "tabular mt-3 block text-[34px] font-semibold leading-none tracking-[-0.035em]",
          attention ? "text-warning" : "text-fg",
          to && "transition-colors group-hover:text-accent",
        )}
      >
        {value}
      </span>
      {children ? <span className="mt-3 block text-small text-fg-muted">{children}</span> : null}
    </>
  );
  const cls = "group block py-6 sm:px-6 sm:first:pl-0";
  return to ? (
    <Link to={to} className={cls}>
      {body}
    </Link>
  ) : (
    <div className={cls}>{body}</div>
  );
}

function AdminBand({ base }: { base: string }) {
  const { can } = useCurrentSession();
  const overview = useAdminOverview();
  if (overview.isPending) {
    return (
      <LoadingRegion label="Loading workspace operations">
        <div className="grid grid-cols-2 gap-6 border-y border-border py-6 lg:grid-cols-4">
          {Array.from({ length: 4 }, (_, i) => (
            <Skeleton key={i} className="h-16" />
          ))}
        </div>
      </LoadingRegion>
    );
  }
  if (overview.isError) {
    return (
      <ErrorState
        title="Couldn't load workspace operations"
        error={overview.error}
        onRetry={() => void overview.refetch()}
      />
    );
  }
  const data = overview.data;
  const runs = data.agents?.runs_last_30_days ?? {};
  const totalRuns = Object.values(runs).reduce((a, b) => a + b, 0);
  const calls = (data.usage_last_30_days ?? []).reduce((a, r) => a + r.attempts, 0);
  const failedCalls = (data.usage_last_30_days ?? []).reduce((a, r) => a + r.failed, 0);
  const pending = data.agents?.pending_approvals ?? 0;
  const ordered = STATUS_ORDER.filter((s) => runs[s]).concat(
    Object.keys(runs).filter((s) => !STATUS_ORDER.includes(s)),
  );
  return (
    <section
      aria-label="Workspace operations"
      className="grid grid-cols-2 border-y border-border sm:divide-x sm:divide-border lg:grid-cols-4"
    >
      <Metric label="Agent runs · 30 days" value={number.format(totalRuns)} to={`${base}/agents`}>
        {ordered.length ? (
          <span className="flex flex-wrap gap-x-3 gap-y-1">
            {ordered.map((s) => (
              <span key={s} className="tabular">
                {number.format(runs[s] ?? 0)} {runStatus(s).label.toLowerCase()}
              </span>
            ))}
          </span>
        ) : (
          "No runs yet"
        )}
      </Metric>
      <Metric
        label="Waiting for approval"
        value={number.format(pending)}
        attention={pending > 0}
        to={can("approvals:decide") ? `${base}/agents/approvals` : undefined}
      >
        {pending > 0 ? "Tool calls blocked on a decision" : "Nothing blocked"}
      </Metric>
      <Metric
        label="Tools"
        value={`${number.format(data.tools?.enabled ?? 0)}/${number.format(data.tools?.total ?? 0)}`}
        to={`${base}/developer`}
      >
        enabled · {number.format(data.tools?.requires_approval ?? 0)} need approval
      </Metric>
      <Metric label="Model calls · 30 days" value={number.format(calls)} to={`${base}/developer`}>
        {failedCalls > 0 ? `${number.format(failedCalls)} failed` : "No failures"}
      </Metric>
    </section>
  );
}

function RecentRuns({ base, slug }: { base: string; slug: string }) {
  const runs = useAgentRuns();
  const agents = useAgents();
  const names = new Map(agents.data?.items.map((a) => [a.id, a.name]));
  const items = runs.data?.pages[0]?.items.slice(0, 4) ?? [];
  return (
    <section aria-labelledby="recent-runs">
      <div className="flex h-10 items-center justify-between border-b border-border">
        <h2 id="recent-runs" className="label">
          Recent agent runs
        </h2>
        <Link to={`${base}/agents`} className="rounded text-small text-fg-muted hover:text-fg">
          All runs
        </Link>
      </div>
      {runs.isPending ? (
        <LoadingRegion label="Loading recent runs">
          <div className="flex flex-col gap-3 py-4">
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        </LoadingRegion>
      ) : runs.isError ? (
        <div className="py-3">
          <ErrorState
            title="Couldn't load runs"
            error={runs.error}
            onRetry={() => void runs.refetch()}
          />
        </div>
      ) : items.length === 0 ? (
        <p className="flex items-center gap-2 py-4 text-body text-fg-muted">
          <Bot className="size-4" aria-hidden="true" />
          No agent runs yet.
        </p>
      ) : (
        <ul>
          {items.map((run) => (
            <RunRow key={run.id} run={run} agentName={names.get(run.agent_id)} slug={slug} />
          ))}
        </ul>
      )}
    </section>
  );
}

export function OperationsBand() {
  const { me, can } = useCurrentSession();
  const base = `/w/${me.tenant.slug}`;
  const admin = can("tenant:update");
  const agents = can("agents:read");
  if (!admin && !agents) return null;
  return (
    <div className="flex flex-col gap-8">
      {admin ? <AdminBand base={base} /> : null}
      {agents ? <RecentRuns base={base} slug={me.tenant.slug} /> : null}
    </div>
  );
}
