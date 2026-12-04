/**
 * Shown inside the shell while a page's code loads on the first render of a deep link. It
 * reserves the page's height, so the shell doesn't jump, and stays invisible for a moment so a
 * fast load never flashes.
 */
import { LoadingRegion } from "@/components/ui/feedback";

export function PageFallback({ label = "Loading page" }: { label?: string }) {
  return (
    <div className="min-h-[60vh]">
      <LoadingRegion label={label}>
        <div className="flex flex-col gap-4" aria-hidden="true">
          <div className="h-7 w-48 animate-pulse rounded-md bg-surface-hover" />
          <div className="h-4 w-80 max-w-full animate-pulse rounded-md bg-surface-hover" />
          <div className="mt-4 h-40 w-full animate-pulse rounded-lg bg-surface-hover" />
        </div>
      </LoadingRegion>
    </div>
  );
}
