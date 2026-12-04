/**
 * The landing page's agent run (design workstream): a still of the run timeline, with sample
 * data, in the product's own vocabulary (the event types the backend records: started,
 * tool_result, approval_requested, answered, finished). Not a live view and labelled as such.
 */
import { CircleCheck, Flag, Play, Search, ShieldAlert, Wrench } from "lucide-react";
import type { ComponentType } from "react";
import { cn } from "@/lib/cn";

interface SampleStep {
  icon: ComponentType<{ className?: string }>;
  title: string;
  detail: string;
  at: string;
  tone: "neutral" | "info" | "warning" | "success";
}

const STEPS: SampleStep[] = [
  {
    icon: Play,
    title: "Run started",
    detail: "tool_loop · up to 8 steps",
    at: "+0 ms",
    tone: "info",
  },
  {
    icon: Search,
    title: "Called docs.search",
    detail: "5 passages · 5 new",
    at: "+5.9 s",
    tone: "success",
  },
  {
    icon: ShieldAlert,
    title: "Waiting for approval to call helpdesk.create_ticket",
    detail: "Expires 15 min after the request",
    at: "+13.7 s",
    tone: "warning",
  },
  {
    icon: Wrench,
    title: "Called helpdesk.create_ticket",
    detail: "212 characters · 840 ms",
    at: "+2 min 41 s",
    tone: "success",
  },
  {
    icon: CircleCheck,
    title: "Answered from the retrieved passages",
    detail: "3 sources cited",
    at: "+2 min 49 s",
    tone: "success",
  },
  { icon: Flag, title: "Run succeeded", detail: "6 steps", at: "+2 min 49 s", tone: "success" },
];

const RING = {
  neutral: "border-border-strong/50 text-fg-muted",
  info: "border-info/40 text-info",
  warning: "border-warning/50 text-warning",
  success: "border-success/40 text-success",
} as const;

export function AgentRunIllustration() {
  return (
    <figure className="m-0">
      <div className="mk-run overflow-hidden rounded-xl border border-border" aria-hidden="true">
        <div className="flex items-center justify-between gap-3 border-b border-border px-5 py-3.5">
          <div className="min-w-0">
            <p className="label">Vendor risk analyst · v2</p>
            <p className="mt-1 truncate text-[15px] font-medium text-fg">
              File a ticket for each critical vendor risk
            </p>
          </div>
          <span className="inline-flex h-6 shrink-0 items-center gap-1.5 rounded-full border border-success/25 bg-success/12 px-2.5 text-caption text-success">
            <span className="size-1.5 rounded-full bg-success" />
            Succeeded
          </span>
        </div>
        <ol className="px-5 py-5">
          {STEPS.map((step, i) => (
            <li
              key={step.title}
              className="mk-run-step grid grid-cols-[24px_minmax(0,1fr)_auto] gap-x-4 pb-4 last:pb-0"
              style={{ ["--mk-i" as string]: i }}
            >
              <span
                className={cn(
                  "relative z-[1] flex size-6 items-center justify-center rounded-full border bg-bg",
                  RING[step.tone],
                )}
              >
                <step.icon className="size-3" />
              </span>
              <span className="min-w-0">
                <span className="block truncate text-[14px] font-medium text-fg">{step.title}</span>
                <span className="block text-[13px] text-fg-muted">{step.detail}</span>
              </span>
              <span className="pt-0.5 font-mono text-[11px] text-fg-subtle">{step.at}</span>
            </li>
          ))}
        </ol>
      </div>
      <figcaption className="mt-4 text-small text-fg-muted">
        Illustration of an agent run with sample data, in the run timeline&apos;s own words.
      </figcaption>
    </figure>
  );
}
