/**
 * Agents frame: Runs, Approvals (approvals:decide) and Agents (definitions). The page header
 * states what agents are allowed to do here, in the workspace's own terms.
 */
import { Suspense } from "react";
import { NavLink, Outlet, useMatch } from "react-router";
import { PageFallback } from "@/app/shell/PageFallback";
import { useCurrentSession } from "@/auth/SessionProvider";
import { cn } from "@/lib/cn";
import { usePendingApprovalCount } from "./pending";

const tabClass = ({ isActive }: { isActive: boolean }) =>
  cn(
    "-mb-px flex h-9 items-center gap-2 border-b-2 px-1 text-body",
    isActive
      ? "border-accent font-medium text-fg"
      : "border-transparent text-fg-muted hover:text-fg",
  );

export function AgentsLayout() {
  const { me, can } = useCurrentSession();
  const base = `/w/${me.tenant.slug}/agents`;
  const pending = usePendingApprovalCount();
  const onList = useMatch("/w/:slug/agents");
  const onRun = useMatch("/w/:slug/agents/runs/*");
  const onRuns = onList ?? onRun;

  return (
    <div className="flex flex-col gap-6">
      <div className="max-w-[72ch]">
        <p className="text-body text-fg-muted">
          Agents answer from your documents and, where an owner has registered tools, call them.
          Tool calls that need approval wait for a person. Every run keeps a timeline of what it
          did.
        </p>
      </div>
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-border">
        <nav aria-label="Agents sections" className="flex gap-5">
          <NavLink to={base} end className={() => tabClass({ isActive: !!onRuns })}>
            Runs
          </NavLink>
          {can("approvals:decide") ? (
            <NavLink to={`${base}/approvals`} className={tabClass}>
              Approvals
              {pending ? (
                <span
                  className="tabular rounded-full bg-warning/12 px-1.5 text-caption text-warning"
                  aria-label={`${pending} waiting`}
                >
                  {pending}
                </span>
              ) : null}
            </NavLink>
          ) : null}
          <NavLink to={`${base}/definitions`} className={tabClass}>
            Agents
          </NavLink>
        </nav>
      </div>
      <Suspense fallback={<PageFallback label="Loading agents" />}>
        <Outlet />
      </Suspense>
    </div>
  );
}
