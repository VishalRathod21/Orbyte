/**
 * Knowledge Base frame (screen-specifications.md D): the Documents and Review tabs, the upload
 * button, and the page-wide drop target. Children render the active tab.
 */
import { Upload } from "lucide-react";
import { Suspense, useRef, useState, type DragEvent } from "react";
import { NavLink, Outlet, useMatch } from "react-router";
import { PageFallback } from "@/app/shell/PageFallback";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cn";
import { useFlaggedCount } from "./queries";
import { useUploads } from "./UploadProvider";

function hasFiles(event: DragEvent): boolean {
  return Array.from(event.dataTransfer.types).includes("Files");
}

const tabClass = ({ isActive }: { isActive: boolean }) =>
  cn(
    "-mb-px flex h-9 items-center gap-2 border-b-2 px-1 text-body",
    isActive
      ? "border-accent font-medium text-fg"
      : "border-transparent text-fg-muted hover:text-fg",
  );

export function KnowledgeLayout() {
  const { me, can } = useCurrentSession();
  const uploads = useUploads();
  const canReview = can("tenant:update");
  const flagged = useFlaggedCount(canReview);
  const base = `/w/${me.tenant.slug}/knowledge`;
  const onReview = useMatch("/w/:slug/knowledge/review");
  const depth = useRef(0);
  const [dropping, setDropping] = useState(false);

  const dragHandlers = uploads.allowed
    ? {
        onDragEnter: (event: DragEvent) => {
          if (!hasFiles(event)) return;
          depth.current += 1;
          setDropping(true);
        },
        onDragOver: (event: DragEvent) => {
          if (hasFiles(event)) event.preventDefault();
        },
        onDragLeave: (event: DragEvent) => {
          if (!hasFiles(event)) return;
          depth.current = Math.max(0, depth.current - 1);
          if (depth.current === 0) setDropping(false);
        },
        onDrop: (event: DragEvent) => {
          if (!hasFiles(event)) return;
          event.preventDefault();
          depth.current = 0;
          setDropping(false);
          uploads.openDialog(Array.from(event.dataTransfer.files));
        },
      }
    : {};

  return (
    <div className="relative flex min-h-[60vh] flex-col gap-4" {...dragHandlers}>
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-border">
        <nav aria-label="Knowledge Base sections" className="flex gap-5">
          <NavLink to={base} className={() => tabClass({ isActive: !onReview })}>
            Documents
          </NavLink>
          {canReview ? (
            <NavLink to={`${base}/review`} className={tabClass}>
              Review
              {flagged.count ? (
                <span
                  className="tabular rounded-full bg-warning/12 px-1.5 text-caption text-warning"
                  aria-label={`${flagged.count}${flagged.more ? " or more" : ""} flagged`}
                >
                  {flagged.count}
                  {flagged.more ? "+" : ""}
                </span>
              ) : null}
            </NavLink>
          ) : null}
        </nav>
        {uploads.allowed ? (
          <Button variant="primary" className="mb-2" onClick={() => uploads.openDialog()}>
            <Upload aria-hidden="true" />
            Upload documents
            {uploads.activeCount > 0 ? (
              <span className="tabular" aria-label={`${uploads.activeCount} uploading`}>
                ({uploads.activeCount})
              </span>
            ) : null}
          </Button>
        ) : null}
      </div>
      <Suspense fallback={<PageFallback label="Loading documents" />}>
        <Outlet />
      </Suspense>
      {dropping ? (
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center rounded-lg border-2 border-dashed border-accent bg-bg/90"
        >
          <p className="text-h2 text-fg">Drop .txt or .md files to upload</p>
        </div>
      ) : null}
    </div>
  );
}
