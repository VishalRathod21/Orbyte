/** Building blocks shared by the settings sections. */
import { Check, Copy, Lock } from "lucide-react";
import { useState, type ReactNode } from "react";
import { errorMessage, isApiError } from "@/api/errors";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cn";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useToast } from "@/components/ui/toast";

export function Section({
  id,
  title,
  description,
  action,
  wide = false,
  children,
}: {
  id: string;
  title: string;
  description?: ReactNode;
  action?: ReactNode;
  /** Tables need the full width: the heading then sits above the content, not beside it. */
  wide?: boolean;
  children: ReactNode;
}) {
  return (
    <section
      aria-labelledby={id}
      className={cn(
        "grid gap-x-10 gap-y-5 border-t border-border py-8 first:border-t-0 first:pt-0",
        !wide && "xl:grid-cols-[208px_minmax(0,1fr)]",
      )}
    >
      <div
        className={cn(
          "flex flex-wrap items-start justify-between gap-3",
          !wide && "xl:flex-col xl:justify-start",
        )}
      >
        <div className="min-w-0">
          <h2 id={id} className="text-h2 text-fg">
            {title}
          </h2>
          {description ? (
            <p className="mt-1.5 max-w-[52ch] text-body text-fg-muted">{description}</p>
          ) : null}
        </div>
        {action}
      </div>
      <div className="min-w-0">{children}</div>
    </section>
  );
}

/** A capability the backend doesn't have yet: said plainly, never simulated. */
export function Unavailable({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="flex gap-3 border-l-2 border-border py-1 pl-4">
      <Lock className="mt-0.5 size-4 shrink-0 text-fg-subtle" aria-hidden="true" />
      <div>
        <p className="text-body font-medium text-fg">{title}</p>
        <p className="mt-1 text-body text-fg-muted">{children}</p>
      </div>
    </div>
  );
}

export function Facts({ rows }: { rows: Array<[string, ReactNode]> }) {
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-2 text-body">
      {rows.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-fg-muted">{label}</dt>
          <dd className="min-w-0 break-words text-fg">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

/**
 * Report a failed change. A 403 also refreshes the user's permissions (the role may have
 * changed); a response from a previous workspace ("stale") is dropped silently.
 */
export function useReportError() {
  const toast = useToast();
  const { refetchMe } = useCurrentSession();
  return (title: string, error: unknown, overrides: Partial<Record<number, string>> = {}) => {
    if (isApiError(error) && error.kind === "stale") return;
    if (isApiError(error) && error.status === 403) refetchMe();
    const custom = isApiError(error) && error.kind === "http" ? overrides[error.status] : undefined;
    const reference = isApiError(error) && error.requestId ? ` Reference: ${error.requestId}` : "";
    toast({ title, description: `${custom ?? errorMessage(error)}${reference}`, tone: "error" });
  };
}

/**
 * Shows a secret the server returns exactly once (an API key, an invitation link). The value
 * lives only in the caller's component state. The dialog can't be dismissed by Escape or an
 * outside click, so it isn't lost by accident, and closing it clears the value.
 */
export function OneTimeSecretDialog({
  open,
  title,
  description,
  label,
  value,
  onClose,
}: {
  open: boolean;
  title: string;
  description: ReactNode;
  label: string;
  value: string;
  onClose: () => void;
}) {
  const toast = useToast();
  const [copied, setCopied] = useState(false);
  return (
    <Dialog open={open} onOpenChange={() => undefined}>
      <DialogContent
        width="form"
        hideClose
        onEscapeKeyDown={(event) => event.preventDefault()}
        onPointerDownOutside={(event) => event.preventDefault()}
        onInteractOutside={(event) => event.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription asChild>
            <div>{description}</div>
          </DialogDescription>
        </DialogHeader>
        <label htmlFor="one-time-secret" className="text-body font-medium text-fg">
          {label}
        </label>
        <div className="mt-1.5 flex gap-2">
          <input
            id="one-time-secret"
            readOnly
            value={value}
            spellCheck={false}
            autoComplete="off"
            onFocus={(event) => event.target.select()}
            className="h-8 min-w-0 flex-1 rounded-md border border-border-strong bg-bg px-3 font-mono text-mono text-fg"
          />
          <Button
            variant="secondary"
            onClick={() =>
              void navigator.clipboard?.writeText(value).then(
                () => setCopied(true),
                () =>
                  toast({
                    title: "Couldn't copy. Select the text and copy it manually.",
                    tone: "error",
                  }),
              )
            }
          >
            {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
            {copied ? "Copied" : "Copy"}
          </Button>
        </div>
        <p className="mt-3 text-small text-fg-muted">
          Orbyte won&apos;t show this again. It isn&apos;t stored in this browser.
        </p>
        <DialogFooter>
          <Button
            variant="primary"
            onClick={() => {
              setCopied(false);
              onClose();
            }}
          >
            Done, I&apos;ve saved it
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export const selectClass =
  "h-8 rounded-md border border-border-strong bg-surface px-2 text-body text-fg focus-visible:border-focus disabled:cursor-not-allowed disabled:opacity-40";
