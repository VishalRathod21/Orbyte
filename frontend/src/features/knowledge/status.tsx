/**
 * Status and trust indicators (design-system.md, Status indicators). Labels use the backend's
 * exact states; colour is never the only signal.
 */
import { Check, Info } from "lucide-react";
import type { DocumentOut, IngestionStatus, TrustFilter, TrustLevel } from "@/api/types";
import { Badge, StatusDot, type StatusTone } from "@/components/ui/feedback";
import { Tooltip } from "@/components/ui/tooltip";
import { isStaleProcessing } from "./polling";

export const INGESTION_LABEL: Record<IngestionStatus, string> = {
  pending: "Queued",
  processing: "Processing",
  ready: "Ready",
  failed: "Failed",
  cancelled: "Cancelled",
};

const INGESTION_TONE: Record<IngestionStatus, StatusTone> = {
  pending: "neutral",
  processing: "warning",
  ready: "success",
  failed: "danger",
  cancelled: "neutral",
};

export const TRUST_LABEL: Record<TrustFilter, string> = {
  clean: "Clean",
  flagged: "Flagged",
  approved: "Approved",
  quarantined: "Quarantined",
  unscreened: "Unscreened",
};

const TRUST_TONE: Record<TrustLevel, StatusTone> = {
  clean: "success",
  flagged: "warning",
  approved: "success",
  quarantined: "danger",
};

/** `ingestion.error_code` in human words (screen-specifications.md D1). */
export function ingestionErrorText(code: string | null | undefined): string {
  switch (code) {
    case "object_missing":
    case "content_mismatch":
      return "The stored file is missing or changed. Upload it again.";
    case "invalid_content":
    case "no_content":
      return "The file has no readable text.";
    case "too_many_chunks":
      return "The document is too large to index.";
    case "embedding_model_unavailable":
    case "embedding_failed":
    case "vector_store_unavailable":
    case "storage_unavailable":
      return "A processing service was unavailable. Retry processing.";
    default:
      return code
        ? `Processing failed (${code}). Retry, or contact an administrator.`
        : "Processing failed. Retry, or contact an administrator.";
  }
}

export function IngestionStatusLabel({
  doc,
  now = Date.now(),
}: {
  doc: DocumentOut;
  now?: number;
}) {
  const ingestion = doc.ingestion;
  if (!ingestion) return <span className="text-small text-fg-subtle">—</span>;
  const stale = isStaleProcessing(doc, now);
  const hint =
    ingestion.status === "failed"
      ? ingestionErrorText(ingestion.error_code)
      : stale
        ? "No progress for over 15 minutes. Retry processing."
        : null;
  return (
    <span className="inline-flex items-center gap-1.5">
      <StatusDot
        tone={stale ? "neutral" : INGESTION_TONE[ingestion.status]}
        label={stale ? "Processing (stalled)" : INGESTION_LABEL[ingestion.status]}
        pulse={ingestion.status === "processing" && !stale}
      />
      {hint ? (
        <Tooltip content={<span className="block max-w-[260px]">{hint}</span>} side="top">
          <button
            type="button"
            aria-label={hint}
            onClick={(event) => event.stopPropagation()}
            className="rounded text-fg-muted hover:text-fg"
          >
            <Info className="size-3.5" aria-hidden="true" />
          </button>
        </Tooltip>
      ) : null}
    </span>
  );
}

/** Trust badge, or a dash while a document has no screening record yet. */
export function TrustBadge({ doc }: { doc: DocumentOut }) {
  const level = doc.trust?.level;
  if (!level) {
    const settled = doc.ingestion?.status === "ready";
    return settled ? (
      <Badge tone="neutral">Unscreened</Badge>
    ) : (
      <span className="text-small text-fg-subtle" aria-label="Not screened yet">
        —
      </span>
    );
  }
  return (
    <Badge tone={TRUST_TONE[level]}>
      {level === "approved" ? <Check className="size-3" aria-hidden="true" /> : null}
      {TRUST_LABEL[level]}
    </Badge>
  );
}
