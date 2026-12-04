import { AlertCircle } from "lucide-react";

/** Form-level error above the submit button, announced to screen readers. */
export function FormError({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div
      role="alert"
      className="flex items-start gap-2 rounded-md border border-danger/40 bg-danger/12 px-3 py-2 text-small text-fg"
    >
      <AlertCircle className="mt-0.5 size-4 shrink-0 text-danger" aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}
