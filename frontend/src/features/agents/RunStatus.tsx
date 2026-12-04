/**
 * Run status pill and the stage rail (Queued → Running → Approval → Finished).
 * Status is never colour-only: every state has a dot, a word and (on the rail) a shape.
 */
import { Check, Minus, X } from "lucide-react";
import type { StatusTone } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { runStatus, type Stage } from "./presentation";

const PILL: Record<StatusTone, string> = {
  success: "text-success bg-success/12 border-success/25",
  warning: "text-warning bg-warning/12 border-warning/25",
  danger: "text-danger bg-danger/12 border-danger/25",
  info: "text-info bg-info/12 border-info/25",
  neutral: "text-fg-muted bg-neutral/12 border-border",
};

const DOT: Record<StatusTone, string> = {
  success: "bg-success",
  warning: "bg-warning",
  danger: "bg-danger",
  info: "bg-info",
  neutral: "bg-neutral",
};

export function RunStatusPill({ status, className }: { status: string; className?: string }) {
  const view = runStatus(status);
  return (
    <span
      className={cn(
        "inline-flex h-6 shrink-0 items-center gap-1.5 rounded-full border px-2.5 text-caption",
        PILL[view.tone],
        className,
      )}
    >
      <span
        aria-hidden="true"
        className={cn("nx-live-dot size-1.5 rounded-full", DOT[view.tone], view.live && "is-live")}
      />
      {view.label}
    </span>
  );
}

const STAGE_TEXT: Record<Stage["state"], string> = {
  done: "done",
  current: "in progress",
  upcoming: "not started",
  failed: "failed",
  skipped: "not needed",
};

export function StageRail({ stages }: { stages: readonly Stage[] }) {
  return (
    <ol aria-label="Run stages" className="nx-stage-rail grid grid-cols-4">
      {stages.map((stage, i) => (
        <li
          key={stage.id}
          data-state={stage.state}
          className="nx-stage relative flex flex-col gap-3 pr-4"
          aria-current={stage.state === "current" ? "step" : undefined}
        >
          <div className="flex items-center">
            <span className="nx-stage-node relative z-[1] flex size-6 shrink-0 items-center justify-center rounded-full border">
              {stage.state === "done" ? (
                <Check className="size-3.5" aria-hidden="true" />
              ) : stage.state === "failed" ? (
                <X className="size-3.5" aria-hidden="true" />
              ) : stage.state === "skipped" ? (
                <Minus className="size-3.5" aria-hidden="true" />
              ) : (
                <span className="nx-stage-core size-2 rounded-full" aria-hidden="true" />
              )}
            </span>
            {i < stages.length - 1 ? (
              <span aria-hidden="true" className="nx-stage-line ml-2 h-px flex-1" />
            ) : null}
          </div>
          <div className="flex flex-col">
            <span className="text-body font-medium text-fg">{stage.label}</span>
            <span className="label normal-case tracking-normal">{STAGE_TEXT[stage.state]}</span>
          </div>
        </li>
      ))}
    </ol>
  );
}
