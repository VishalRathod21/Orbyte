/**
 * Workspace re-index (`POST /v1/documents/reindex`, `tenant:update`, user sessions only). The
 * endpoint is paged: the dialog loops over `next_after` until it is null and shows the running
 * totals the API returns. Re-indexing rebuilds vectors only; it never changes trust.
 */
import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { errorMessage } from "@/api/errors";
import { keys } from "@/api/keys";
import type { BulkReindexOut } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useBulkReindexPage } from "./queries";

type Totals = Omit<BulkReindexOut, "next_after">;
const ZERO: Totals = {
  considered: 0,
  queued: 0,
  already_complete: 0,
  unknown: 0,
  publish_failed: 0,
};
type Phase = "idle" | "running" | "done" | "stopped" | "error";

export function BulkReindexDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const client = useQueryClient();
  const { me } = useCurrentSession();
  const page = useBulkReindexPage();
  const [onlyIncomplete, setOnlyIncomplete] = useState(true);
  const [phase, setPhase] = useState<Phase>("idle");
  const [totals, setTotals] = useState<Totals>(ZERO);
  const [error, setError] = useState<string | null>(null);
  const stop = useRef(false);

  const run = async () => {
    stop.current = false;
    setPhase("running");
    setTotals(ZERO);
    setError(null);
    let after: string | null = null;
    let sum = ZERO;
    try {
      do {
        const result: BulkReindexOut = await page.mutateAsync({
          only_incomplete: onlyIncomplete,
          after,
          limit: 200,
        });
        sum = {
          considered: sum.considered + result.considered,
          queued: sum.queued + result.queued,
          already_complete: sum.already_complete + result.already_complete,
          unknown: sum.unknown + result.unknown,
          publish_failed: sum.publish_failed + result.publish_failed,
        };
        setTotals(sum);
        after = result.next_after;
      } while (after && !stop.current);
      setPhase(after ? "stopped" : "done");
    } catch (err) {
      setError(errorMessage(err));
      setPhase("error");
    } finally {
      void client.invalidateQueries({ queryKey: keys.documents(me.tenant.id) });
    }
  };

  const running = phase === "running";
  const close = (next: boolean) => {
    if (running) return; // stop first: the loop would keep sending pages behind a closed dialog
    onOpenChange(next);
    if (!next) {
      setPhase("idle");
      setTotals(ZERO);
      setError(null);
    }
  };

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent width="form" hideClose={running}>
        <DialogHeader>
          <DialogTitle>Re-index workspace</DialogTitle>
          <DialogDescription>
            Rebuilds search vectors for documents that finished processing. Review status never
            changes. Documents stay available while this runs.
          </DialogDescription>
        </DialogHeader>
        <fieldset disabled={running} className="flex flex-col gap-2">
          <legend className="sr-only">Which documents</legend>
          <label className="flex items-start gap-2 text-body text-fg">
            <input
              type="radio"
              name="scope"
              className="mt-1 accent-[rgb(var(--accent))]"
              checked={onlyIncomplete}
              onChange={() => setOnlyIncomplete(true)}
            />
            <span>
              Only incomplete documents (recommended)
              <span className="block text-small text-fg-muted">
                Skips documents whose vectors are already complete.
              </span>
            </span>
          </label>
          <label className="flex items-start gap-2 text-body text-fg">
            <input
              type="radio"
              name="scope"
              className="mt-1 accent-[rgb(var(--accent))]"
              checked={!onlyIncomplete}
              onChange={() => setOnlyIncomplete(false)}
            />
            <span>
              All documents
              <span className="block text-small text-fg-muted">
                Re-embeds everything. Slower; use after changing the embedding setup.
              </span>
            </span>
          </label>
        </fieldset>
        {phase !== "idle" ? (
          <div
            role="status"
            aria-live="polite"
            className="mt-4 rounded-md border border-border bg-bg p-3"
          >
            <p className="text-body font-medium text-fg">
              {phase === "running"
                ? "Queuing…"
                : phase === "done"
                  ? "Finished queuing."
                  : phase === "stopped"
                    ? "Stopped. Documents queued so far will still be re-indexed."
                    : "Stopped by an error."}
            </p>
            <dl className="tabular mt-2 grid grid-cols-[1fr_auto] gap-x-6 gap-y-1 text-small text-fg-muted">
              <dt>Considered</dt>
              <dd>{totals.considered}</dd>
              <dt>Queued for re-index</dt>
              <dd>{totals.queued}</dd>
              <dt>Already complete</dt>
              <dd>{totals.already_complete}</dd>
              <dt>Index state unknown</dt>
              <dd>{totals.unknown}</dd>
              <dt>Couldn&apos;t be queued</dt>
              <dd>{totals.publish_failed}</dd>
            </dl>
            {error ? <p className="mt-2 text-small text-danger">{error}</p> : null}
          </div>
        ) : null}
        <DialogFooter>
          {running ? (
            <Button
              variant="secondary"
              onClick={() => {
                stop.current = true;
              }}
            >
              Stop after this batch
            </Button>
          ) : (
            <>
              <Button variant="secondary" onClick={() => close(false)}>
                {phase === "idle" ? "Cancel" : "Close"}
              </Button>
              <Button variant="primary" onClick={() => void run()}>
                {phase === "idle" ? "Start re-index" : "Run again"}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
