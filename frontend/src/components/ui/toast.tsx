/**
 * Toasts (design-system.md): bottom-right, at most 3, success auto-dismisses after 5 s, errors
 * stay until dismissed; status for success, alert for errors; one optional action.
 */
import * as ToastPrimitive from "@radix-ui/react-toast";
import { X } from "lucide-react";
import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { cn } from "@/lib/cn";

export type ToastTone = "success" | "error" | "info";

export interface ToastInput {
  title: string;
  description?: string;
  tone?: ToastTone;
  action?: { label: string; onClick: () => void };
}

interface ToastItem extends ToastInput {
  id: number;
}

const MAX_TOASTS = 3;

const ToastContext = createContext<((toast: ToastInput) => void) | null>(null);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const push = useCallback((toast: ToastInput) => {
    setItems((current) =>
      [...current, { ...toast, id: Date.now() + Math.random() }].slice(-MAX_TOASTS),
    );
  }, []);
  const dismiss = (id: number) => setItems((current) => current.filter((t) => t.id !== id));
  const value = useMemo(() => push, [push]);

  return (
    <ToastContext.Provider value={value}>
      <ToastPrimitive.Provider swipeDirection="right" duration={5000}>
        {children}
        {items.map((item) => {
          const isError = item.tone === "error";
          return (
            <ToastPrimitive.Root
              key={item.id}
              type={isError ? "foreground" : "background"}
              duration={isError ? Number.POSITIVE_INFINITY : 5000}
              onOpenChange={(open) => !open && dismiss(item.id)}
              className={cn(
                "surface-invert nx-toast relative flex w-full items-start gap-3 rounded-lg border-l-2 py-3.5 pl-4 pr-11 shadow-float sm:w-[360px]",
                isError
                  ? "border-danger"
                  : item.tone === "success"
                    ? "border-success"
                    : "border-border-strong",
              )}
            >
              <div className="flex flex-1 flex-col gap-1">
                <ToastPrimitive.Title
                  className={cn("text-body font-medium", isError ? "text-danger" : "text-fg")}
                >
                  {item.title}
                </ToastPrimitive.Title>
                {item.description ? (
                  <ToastPrimitive.Description className="text-small text-fg-muted">
                    {item.description}
                  </ToastPrimitive.Description>
                ) : null}
              </div>
              {item.action ? (
                <ToastPrimitive.Action altText={item.action.label} asChild>
                  <button
                    type="button"
                    className="h-7 shrink-0 rounded border border-border-strong/60 px-2.5 text-small font-medium text-fg transition-colors hover:border-border-strong hover:bg-surface-hover"
                    onClick={item.action.onClick}
                  >
                    {item.action.label}
                  </button>
                </ToastPrimitive.Action>
              ) : null}
              <ToastPrimitive.Close
                aria-label="Dismiss"
                className="absolute right-2.5 top-2.5 rounded p-1 text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg"
              >
                <X className="size-4" aria-hidden="true" />
              </ToastPrimitive.Close>
            </ToastPrimitive.Root>
          );
        })}
        <ToastPrimitive.Viewport
          label="Notifications ({hotkey})"
          className="fixed bottom-4 left-4 right-4 z-[60] flex flex-col items-end gap-2 outline-none sm:left-auto"
        />
      </ToastPrimitive.Provider>
    </ToastContext.Provider>
  );
}

export function useToast(): (toast: ToastInput) => void {
  const push = useContext(ToastContext);
  if (!push) throw new Error("useToast outside ToastProvider");
  return push;
}
