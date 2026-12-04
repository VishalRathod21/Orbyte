/**
 * Document actions shared by the table, the detail panel and the review queue: delete, retry
 * processing, re-index, and trust review. State-changing actions confirm first; every outcome is
 * reported; a pending request disables its confirm button, so nothing is sent twice.
 *
 * Visibility of an action is a convenience. The backend authorizes every call, and a 403 here
 * also refreshes the user's permissions (the role may have changed).
 */
import { useCallback, useMemo, useState, type ReactNode } from "react";
import { errorMessage, isApiError } from "@/api/errors";
import type { DocumentOut, TrustDecision } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import {
  allowedDecisions,
  canReindex,
  canRetryIngestion,
  useDeleteDocument,
  useReindex,
  useRetryIngestion,
  useReviewTrust,
} from "./queries";

type Pending =
  | { kind: "delete"; doc: DocumentOut }
  | { kind: "trust"; doc: DocumentOut; decision: TrustDecision }
  | null;

export interface DocumentActions {
  /** What this user may do with this document right now (role and document state). */
  available: (doc: DocumentOut) => {
    retry: boolean;
    reindex: boolean;
    approve: boolean;
    quarantine: boolean;
    remove: boolean;
  };
  retry: (doc: DocumentOut) => void;
  reindex: (doc: DocumentOut) => void;
  requestDelete: (doc: DocumentOut) => void;
  requestTrust: (doc: DocumentOut, decision: TrustDecision) => void;
  /** Document ids with a request in flight (for disabling controls). */
  busy: ReadonlySet<string>;
  /** Render once: the confirmation dialogs. */
  dialogs: ReactNode;
}

export function useDocumentActions(
  options: { onDeleted?: (doc: DocumentOut) => void } = {},
): DocumentActions {
  const { can, refetchMe } = useCurrentSession();
  const toast = useToast();
  const [pending, setPending] = useState<Pending>(null);
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const remove = useDeleteDocument();
  const retryIngestion = useRetryIngestion();
  const reindexOne = useReindex();
  const review = useReviewTrust();
  const { onDeleted } = options;

  const canWrite = can("documents:write");
  const canReview = can("tenant:update");

  const track = useCallback(async (id: string, work: () => Promise<void>) => {
    setBusy((current) => new Set(current).add(id));
    try {
      await work();
    } finally {
      setBusy((current) => {
        const next = new Set(current);
        next.delete(id);
        return next;
      });
    }
  }, []);

  const fail = useCallback(
    (title: string, error: unknown) => {
      if (isApiError(error) && error.kind === "stale") return; // the workspace changed: say nothing
      if (isApiError(error) && error.status === 403) refetchMe();
      toast({ title, description: errorMessage(error), tone: "error" });
    },
    [toast, refetchMe],
  );

  const available = useCallback(
    (doc: DocumentOut) => {
      const decisions = canReview ? allowedDecisions(doc) : [];
      return {
        retry: canWrite && canRetryIngestion(doc),
        reindex: canWrite && canReindex(doc),
        approve: decisions.includes("approve"),
        quarantine: decisions.includes("quarantine"),
        remove: canWrite,
      };
    },
    [canWrite, canReview],
  );

  const retry = useCallback(
    (doc: DocumentOut) => {
      if (busy.has(doc.id)) return;
      void track(doc.id, async () => {
        try {
          await retryIngestion.mutateAsync(doc.id);
          toast({ title: `Processing restarted for ${doc.filename}.`, tone: "success" });
        } catch (error) {
          fail("Couldn't retry processing", error);
        }
      });
    },
    [busy, track, retryIngestion, toast, fail],
  );

  const reindex = useCallback(
    (doc: DocumentOut) => {
      if (busy.has(doc.id)) return;
      void track(doc.id, async () => {
        try {
          const result = await reindexOne.mutateAsync(doc.id);
          if (result.queued) {
            toast({
              title: `Re-index queued for ${doc.filename}.`,
              description: "Its review status doesn't change. Check the index in a moment.",
              tone: "success",
            });
          } else {
            toast({
              title: "The re-index couldn't be queued",
              description: "The task queue refused it. Try again shortly.",
              tone: "error",
            });
          }
        } catch (error) {
          fail("Couldn't re-index", error);
        }
      });
    },
    [busy, track, reindexOne, toast, fail],
  );

  const confirm = () => {
    if (!pending) return;
    const { doc } = pending;
    void track(doc.id, async () => {
      try {
        if (pending.kind === "delete") {
          await remove.mutateAsync(doc.id);
          toast({ title: `Deleted ${doc.filename}.`, tone: "success" });
          onDeleted?.(doc);
        } else {
          await review.mutateAsync({ id: doc.id, decision: pending.decision });
          toast({
            title:
              pending.decision === "approve"
                ? `Approved ${doc.filename}. It can be used in answers.`
                : `Quarantined ${doc.filename}. It is excluded from answers.`,
            tone: "success",
          });
        }
      } catch (error) {
        if (pending.kind === "delete" && isApiError(error) && error.status === 404) {
          toast({ title: `${doc.filename} was already deleted.`, tone: "info" });
          onDeleted?.(doc);
        } else {
          fail(
            pending.kind === "delete"
              ? "Couldn't delete the document"
              : "Couldn't update the review status",
            error,
          );
        }
      } finally {
        setPending(null);
      }
    });
  };

  const inFlight = pending ? busy.has(pending.doc.id) : false;
  const dialogs = (
    <>
      <ConfirmDialog
        open={pending?.kind === "delete"}
        onOpenChange={(open) => !open && setPending(null)}
        title={`Delete ${pending?.doc.filename ?? "document"}?`}
        description="It disappears from the workspace and from answers immediately. Its file, text and search index are permanently deleted after the workspace's grace period (7 days unless an owner changed it), unless a legal hold applies. This can't be undone from the app."
        confirmLabel="Delete document"
        tone="danger"
        pending={inFlight}
        onConfirm={confirm}
      />
      <ConfirmDialog
        open={pending?.kind === "trust" && pending.decision === "approve"}
        onOpenChange={(open) => !open && setPending(null)}
        title={`Approve ${pending?.doc.filename ?? "document"}?`}
        description="Approved documents are used in answers. Instruction-like text is still withheld from the model at answer time."
        confirmLabel="Approve"
        pending={inFlight}
        onConfirm={confirm}
      />
      <ConfirmDialog
        open={pending?.kind === "trust" && pending.decision === "quarantine"}
        onOpenChange={(open) => !open && setPending(null)}
        title={`Quarantine ${pending?.doc.filename ?? "document"}?`}
        description="Quarantined documents are excluded from all answers immediately. You can approve them later."
        confirmLabel="Quarantine"
        tone="danger"
        pending={inFlight}
        onConfirm={confirm}
      />
    </>
  );

  return useMemo(
    () => ({
      available,
      retry,
      reindex,
      requestDelete: (doc) => setPending({ kind: "delete", doc }),
      requestTrust: (doc, decision) => {
        // Only transitions the backend's state machine allows are ever offered or sent.
        if (canReview && allowedDecisions(doc).includes(decision))
          setPending({ kind: "trust", doc, decision });
      },
      busy,
      dialogs,
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- dialogs depends on pending/inFlight
    [available, retry, reindex, busy, pending, inFlight, canReview],
  );
}
