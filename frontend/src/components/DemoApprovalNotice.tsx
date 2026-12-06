/**
 * The honest demo notice about approvals (Milestone 7.2, A6 decision, README 15.12/15.13).
 *
 * The public demo runs llama3.2:3b only and declares no tool servers, so no tool can require
 * approval there: approvals cannot happen live. The approval workflow is shown instead in a
 * clearly labelled, pre-recorded demonstration made on the large-memory workstation profile
 * (qwen3:14b). The web build takes no environment (deploy/docker/web.Dockerfile), so the notice
 * is worded to be true wherever it is served: it speaks about the public demo by name.
 *
 * The read-only cloud demo (deploy/cloud-demo) is a different profile: no inference model runs
 * there at all. Its edge marks every page (lib/publicDemo), and on a marked page the notice says
 * that instead, and names no model as running. The recording and its link are the same.
 */
import { Info } from "lucide-react";
import { cn } from "@/lib/cn";
import { isPublicDemo } from "@/lib/publicDemo";

/** Served from frontend/public/demo/ (same origin; the CSP allows media from 'self'). */
export const APPROVAL_DEMO_URL = "/demo/approval-demonstration.webm";
export const APPROVAL_DEMO_RECORDED = "4 December 2026";

export function DemoApprovalNotice({ className }: { className?: string }) {
  const cloudDemo = isPublicDemo();
  return (
    <aside
      role="note"
      aria-label="About approvals in the public demo"
      className={cn(
        "flex gap-3 rounded-md border border-warning/40 bg-warning/12 px-4 py-3 text-small text-fg",
        className,
      )}
    >
      <Info className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
      <div className="flex flex-col gap-1.5">
        <p className="font-semibold">Approvals are not available live in the public demo.</p>
        {cloudDemo ? (
          <p className="text-fg-muted">
            No inference model runs in this public demo. It is retrieval-only: a question returns
            the relevant passages with their citations, and no agent runs, no tool is called and
            nothing waits for approval here. The approval workflow is shown in a pre-recorded
            walkthrough made on a separate workstation, using sample data. It is not a live run of
            this demo.
          </p>
        ) : (
          <p className="text-fg-muted">
            The public demo runs only the small llama3.2:3b model, which cannot drive tool-using
            agents, and it has no tools that require approval. The approval workflow is shown in a
            pre-recorded demonstration made on a large-memory workstation with qwen3:14b, using
            sample data.
          </p>
        )}
        <p>
          <a
            href={APPROVAL_DEMO_URL}
            target="_blank"
            rel="noopener"
            className="font-medium text-fg underline underline-offset-2 hover:text-accent"
          >
            Watch the pre-recorded approval demonstration
          </a>{" "}
          <span className="text-fg-muted">
            (video, recorded {APPROVAL_DEMO_RECORDED}; not live)
          </span>
        </p>
      </div>
    </aside>
  );
}
