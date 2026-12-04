/**
 * When to poll for ingestion status (there is no push API; api-contract.md, "Status polling").
 *
 * A document is ACTIVE while its ingestion is `pending`, or `processing` and still reporting
 * progress. The backend treats a `processing` attempt without progress for 15 minutes as
 * abandoned (STALE_PROCESSING in documents/service.py); such a document is no longer polled and
 * the UI offers "Retry processing" instead.
 *
 * Cadence while anything is active: every 2 s for the first 30 s, every 5 s up to 5 minutes, then
 * every 15 s. No polling when nothing is active or the tab is hidden.
 */
import type { DocumentOut } from "@/api/types";

export const STALE_PROCESSING_MS = 15 * 60_000;
/** `pending` that has waited this long is shown as possibly stuck and polled slowly at most. */
export const FAST_MS = 2_000;
export const NORMAL_MS = 5_000;
export const SLOW_MS = 15_000;
export const FAST_WINDOW_MS = 30_000;
export const NORMAL_WINDOW_MS = 5 * 60_000;

export function isStaleProcessing(doc: DocumentOut, now: number): boolean {
  const ingestion = doc.ingestion;
  return (
    ingestion?.status === "processing" &&
    now - new Date(ingestion.updated_at).getTime() > STALE_PROCESSING_MS
  );
}

export function isActive(doc: DocumentOut, now: number): boolean {
  const status = doc.ingestion?.status;
  if (status === "pending") return true;
  return status === "processing" && !isStaleProcessing(doc, now);
}

/** Milliseconds until the next poll, or false to stop. `activeSince` is when activity began. */
export function pollInterval(
  docs: readonly DocumentOut[],
  activeSince: number | null,
  now: number,
): number | false {
  if (!docs.some((doc) => isActive(doc, now))) return false;
  const elapsed = activeSince === null ? 0 : now - activeSince;
  if (elapsed < FAST_WINDOW_MS) return FAST_MS;
  if (elapsed < NORMAL_WINDOW_MS) return NORMAL_MS;
  return SLOW_MS;
}

/**
 * Tracks when activity began per query, so the cadence can slow down. Returns a function suitable
 * for TanStack Query's `refetchInterval`.
 */
export function createPoller(now: () => number = Date.now) {
  let activeSince: number | null = null;
  return (docs: readonly DocumentOut[] | undefined): number | false => {
    const current = now();
    const interval = pollInterval(docs ?? [], activeSince, current);
    if (interval === false) activeSince = null;
    else activeSince ??= current;
    return interval;
  };
}
