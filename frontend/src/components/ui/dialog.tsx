import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import {
  forwardRef,
  useLayoutEffect,
  useRef,
  type ComponentPropsWithoutRef,
  type ElementRef,
  type HTMLAttributes,
  type MutableRefObject,
} from "react";
import { cn } from "@/lib/cn";

// design-system.md, Dialogs: centered, raised surface, radius 10, 24 px padding, focus trapped,
// Esc closes. Widths: 440 confirm, 560 forms, 640 command menu.
export const Dialog = DialogPrimitive.Root;
export const DialogTrigger = DialogPrimitive.Trigger;
export const DialogClose = DialogPrimitive.Close;

export const DialogOverlay = forwardRef<
  ElementRef<typeof DialogPrimitive.Overlay>,
  ComponentPropsWithoutRef<typeof DialogPrimitive.Overlay>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Overlay
    ref={ref}
    className={cn("nx-overlay fixed inset-0 z-50 bg-black/70", className)}
    {...props}
  />
));
DialogOverlay.displayName = "DialogOverlay";

interface DialogContentProps extends ComponentPropsWithoutRef<typeof DialogPrimitive.Content> {
  width?: "confirm" | "form" | "command";
  hideClose?: boolean;
}

const WIDTH = { confirm: "max-w-[440px]", form: "max-w-[560px]", command: "max-w-[640px]" };

/**
 * Remembers what had the focus when the dialog opened. It renders inside the dialog's content,
 * so its layout effect runs before Radix moves the focus into the dialog (an ordinary effect).
 */
function RememberOpener({ opener }: { opener: MutableRefObject<HTMLElement | null> }) {
  useLayoutEffect(() => {
    const active = document.activeElement;
    opener.current = active instanceof HTMLElement && active !== document.body ? active : null;
  }, [opener]);
  return null;
}

export const DialogContent = forwardRef<
  ElementRef<typeof DialogPrimitive.Content>,
  DialogContentProps
>(({ className, children, width = "form", hideClose = false, onCloseAutoFocus, ...props }, ref) => {
  const opener = useRef<HTMLElement | null>(null);
  return (
    <DialogPrimitive.Portal>
      <DialogOverlay />
      <DialogPrimitive.Content
        ref={ref}
        // Radix returns the focus to its DialogTrigger only, and the dialogs here are opened by
        // ordinary buttons (controlled `open`), so without this a closed dialog left the focus on
        // <body> and a keyboard user lost their place (Milestone 6). Give it back to the opener
        // when it is still on the page; otherwise Radix's default applies.
        onCloseAutoFocus={(event) => {
          onCloseAutoFocus?.(event);
          const target = opener.current;
          if (!event.defaultPrevented && target?.isConnected) {
            event.preventDefault();
            target.focus();
          }
        }}
        className={cn(
          // Fits any viewport: never taller than the screen, long content scrolls inside.
          "nx-dialog fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-32px)] w-[calc(100%-32px)] -translate-x-1/2 -translate-y-1/2 flex-col overflow-y-auto",
          "rounded-lg border border-border bg-surface-raised p-6 shadow-float sm:p-8",
          WIDTH[width],
          className,
        )}
        {...props}
      >
        <RememberOpener opener={opener} />
        {children}
        {hideClose ? null : (
          <DialogPrimitive.Close
            className="absolute right-5 top-5 rounded p-1.5 text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg"
            aria-label="Close"
          >
            <X className="size-4" aria-hidden="true" />
          </DialogPrimitive.Close>
        )}
      </DialogPrimitive.Content>
    </DialogPrimitive.Portal>
  );
});
DialogContent.displayName = "DialogContent";

export function DialogHeader({ className, ...props }: HTMLAttributes<HTMLDivElement>) {
  return <div className={cn("mb-5 flex flex-col gap-2 pr-8", className)} {...props} />;
}

export function DialogFooter({ className, ...props }: HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn(
        "sticky -bottom-6 -mx-6 -mb-6 mt-5 flex flex-col-reverse gap-2 border-t border-border bg-surface-raised px-6 py-4",
        "sm:-bottom-8 sm:-mx-8 sm:-mb-8 sm:flex-row sm:justify-end sm:px-8",
        className,
      )}
      {...props}
    />
  );
}

export const DialogTitle = forwardRef<
  ElementRef<typeof DialogPrimitive.Title>,
  ComponentPropsWithoutRef<typeof DialogPrimitive.Title>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Title
    ref={ref}
    className={cn("text-[20px] font-semibold leading-7 tracking-[-0.02em] text-fg", className)}
    {...props}
  />
));
DialogTitle.displayName = "DialogTitle";

export const DialogDescription = forwardRef<
  ElementRef<typeof DialogPrimitive.Description>,
  ComponentPropsWithoutRef<typeof DialogPrimitive.Description>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Description
    ref={ref}
    className={cn("max-w-[56ch] text-body text-fg-muted", className)}
    {...props}
  />
));
DialogDescription.displayName = "DialogDescription";
