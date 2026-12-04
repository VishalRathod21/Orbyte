/**
 * Status, loading, empty and error building blocks (design-system.md).
 */
import { AlertTriangle, ChevronRight } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { cn } from "@/lib/cn";
import { errorMessage, isApiError, type ErrorContext } from "@/api/errors";
import { Button } from "./button";

export type StatusTone = "success" | "warning" | "danger" | "info" | "neutral";

const DOT: Record<StatusTone, string> = {
  success: "bg-success",
  warning: "bg-warning",
  danger: "bg-danger",
  info: "bg-info",
  neutral: "bg-neutral",
};

const TEXT: Record<StatusTone, string> = {
  success: "text-success bg-success/12",
  warning: "text-warning bg-warning/12",
  danger: "text-danger bg-danger/12",
  info: "text-info bg-info/12",
  neutral: "text-fg-muted bg-neutral/12",
};

/** A dot plus a label: status is never colour-only. */
export function StatusDot({
  tone,
  label,
  pulse = false,
}: {
  tone: StatusTone;
  label: string;
  pulse?: boolean;
}) {
  return (
    <span className="inline-flex items-center gap-2 text-small text-fg-muted">
      <span
        aria-hidden="true"
        className={cn("size-2 rounded-full", DOT[tone], pulse && "animate-pulse")}
      />
      {label}
    </span>
  );
}

export function Badge({
  tone,
  children,
  className,
}: {
  tone: StatusTone;
  children: ReactNode;
  className?: string;
}) {
  return (
    <span
      className={cn(
        "inline-flex h-5 items-center gap-1 rounded-md px-1.5 text-caption",
        TEXT[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

/**
 * Skeleton blocks in the final layout shape. Rendered only after 300 ms, so fast loads don't
 * flash (design-system.md, Skeleton loaders).
 */
export function Skeleton({ className }: { className?: string }) {
  return (
    <div
      aria-hidden="true"
      className={cn("animate-shimmer rounded-md bg-surface-hover", className)}
    />
  );
}

export function useDelayed(ms = 300): boolean {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const id = setTimeout(() => setVisible(true), ms);
    return () => clearTimeout(id);
  }, [ms]);
  return visible;
}

export function LoadingRegion({ label, children }: { label: string; children: ReactNode }) {
  const visible = useDelayed();
  return (
    <div role="status" aria-live="polite" aria-busy="true" className="w-full">
      <span className="sr-only">{label}</span>
      {visible ? children : null}
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  body,
  primary,
  secondary,
}: {
  icon?: ReactNode;
  title: string;
  body: ReactNode;
  primary?: ReactNode;
  secondary?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center gap-3 px-4 py-16 text-center">
      {icon ? <div className="text-fg-subtle [&_svg]:size-6">{icon}</div> : null}
      <h2 className="text-h2 text-fg">{title}</h2>
      <p className="max-w-md text-body text-fg-muted">{body}</p>
      {primary || secondary ? (
        <div className="mt-2 flex gap-2">
          {primary}
          {secondary}
        </div>
      ) : null}
    </div>
  );
}

/**
 * Inline error region: 3 px danger edge, title, one sentence, "Try again", and a Details
 * disclosure with the code, HTTP status and request id. Never server internals.
 */
export function ErrorState({
  title = "Something went wrong",
  error,
  context,
  onRetry,
}: {
  title?: string;
  error: unknown;
  context?: ErrorContext;
  onRetry?: () => void;
}) {
  const api = isApiError(error) ? error : null;
  return (
    <div
      role="alert"
      className="flex flex-col gap-2 rounded-md border-l-[3px] border-danger bg-surface p-4"
    >
      <div className="flex items-center gap-2 text-body font-medium text-fg">
        <AlertTriangle className="size-4 text-danger" aria-hidden="true" />
        {title}
      </div>
      <p className="text-body text-fg-muted">{errorMessage(error, context)}</p>
      <div className="flex items-center gap-3">
        {onRetry ? (
          <Button size="default" variant="secondary" onClick={onRetry}>
            Try again
          </Button>
        ) : null}
        {api && (api.requestId || api.code || api.status) ? (
          <details className="group text-small text-fg-muted">
            <summary className="flex cursor-pointer list-none items-center gap-1 rounded hover:text-fg">
              <ChevronRight
                className="size-3 transition-transform group-open:rotate-90"
                aria-hidden="true"
              />
              Details
            </summary>
            <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 font-mono text-mono">
              {api.code ? (
                <>
                  <dt>Code</dt>
                  <dd>{api.code}</dd>
                </>
              ) : null}
              {api.status ? (
                <>
                  <dt>Status</dt>
                  <dd>{api.status}</dd>
                </>
              ) : null}
              {api.requestId ? (
                <>
                  <dt>Reference</dt>
                  <dd className="select-all break-all">{api.requestId}</dd>
                </>
              ) : null}
            </dl>
          </details>
        ) : null}
      </div>
    </div>
  );
}
