/**
 * The upload queue and dialog for the current workspace. Mounted in the app shell, so transfers
 * continue while the user moves between pages; everything is aborted when the workspace changes
 * or the shell unmounts (sign-out).
 */
import { useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, FileText, RotateCw, Upload, X, XCircle } from "lucide-react";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type DragEvent,
  type ReactNode,
} from "react";
import { keys } from "@/api/keys";
import { useRuntime } from "@/auth/RuntimeContext";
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
import { cn } from "@/lib/cn";
import { ACCEPT_ATTRIBUTE, formatBytes } from "@/lib/documentFiles";
import { UploadManager, type UploadItem } from "./uploadManager";

interface UploadContextValue {
  /** False when the role lacks documents:write (the backend would refuse anyway). */
  allowed: boolean;
  items: readonly UploadItem[];
  activeCount: number;
  openDialog: (files?: readonly File[]) => void;
}

const UploadContext = createContext<UploadContextValue | null>(null);

export function useUploads(): UploadContextValue {
  const value = useContext(UploadContext);
  if (!value) throw new Error("useUploads outside UploadProvider");
  return value;
}

export function UploadProvider({ children }: { children: ReactNode }) {
  const runtime = useRuntime();
  const client = useQueryClient();
  const { me, can } = useCurrentSession();
  const tenantId = me.tenant.id;
  const allowed = can("documents:write");
  const [open, setOpen] = useState(false);

  const manager = useMemo(
    () =>
      new UploadManager({
        uploader: runtime.uploader,
        api: runtime.api,
        onUploaded: () => {
          void client.invalidateQueries({ queryKey: keys.documents(tenantId) });
          void client.invalidateQueries({ queryKey: keys.recentActivity(tenantId) });
        },
      }),
    [runtime, client, tenantId],
  );
  useEffect(() => () => manager.abortAll(), [manager]);

  const items = useSyncExternalStore(manager.subscribe, manager.getSnapshot);
  const activeCount = items.filter((i) =>
    ["queued", "uploading", "checking"].includes(i.state),
  ).length;

  // Leaving the page would cut transfers short: let the browser ask first.
  useEffect(() => {
    if (activeCount === 0) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [activeCount]);

  const openDialog = useCallback(
    (files?: readonly File[]) => {
      if (!allowed) return;
      if (files?.length) manager.add(files);
      setOpen(true);
    },
    [allowed, manager],
  );

  const value = useMemo(
    () => ({ allowed, items, activeCount, openDialog }),
    [allowed, items, activeCount, openDialog],
  );

  return (
    <UploadContext.Provider value={value}>
      {children}
      {allowed ? (
        <UploadDialog open={open} onOpenChange={setOpen} manager={manager} items={items} />
      ) : null}
    </UploadContext.Provider>
  );
}

function UploadDialog({
  open,
  onOpenChange,
  manager,
  items,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  manager: UploadManager;
  items: readonly UploadItem[];
}) {
  const input = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const finished = items.some((i) => !["queued", "uploading", "checking"].includes(i.state));

  const onDrop = (event: DragEvent) => {
    event.preventDefault();
    setOver(false);
    manager.add(Array.from(event.dataTransfer.files));
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent width="form">
        <DialogHeader>
          <DialogTitle>Upload documents</DialogTitle>
          <DialogDescription>
            Text and Markdown files. Each file is stored first, then processed in the background.
          </DialogDescription>
        </DialogHeader>
        <div
          onDragOver={(event) => {
            event.preventDefault();
            setOver(true);
          }}
          onDragLeave={() => setOver(false)}
          onDrop={onDrop}
          className={cn(
            "flex flex-col items-start gap-2 rounded-lg border border-dashed px-5 py-6 text-left transition-colors",
            over ? "border-accent bg-accent/5" : "border-border-strong/70 bg-bg",
          )}
        >
          <Upload className="size-5 text-fg-subtle" aria-hidden="true" />
          <p className="text-body text-fg">
            Drag files here or{" "}
            <button
              type="button"
              className="rounded font-medium text-fg underline underline-offset-2"
              onClick={() => input.current?.click()}
            >
              choose files
            </button>
          </p>
          <p className="text-small text-fg-muted">
            .txt, .md, .markdown · UTF-8 · up to 10 MB each
          </p>
          <input
            ref={input}
            type="file"
            multiple
            accept={ACCEPT_ATTRIBUTE}
            className="sr-only"
            aria-label="Choose files to upload"
            tabIndex={-1}
            onChange={(event) => {
              manager.add(Array.from(event.target.files ?? []));
              event.target.value = ""; // allow choosing the same file again later
            }}
          />
        </div>
        {items.length > 0 ? (
          <>
            <div className="mt-7 flex items-center justify-between border-b border-border pb-2">
              <p className="label">Files</p>
              <p className="label">Transfer</p>
            </div>
            <ul aria-label="Uploads" className="ruled flex max-h-[280px] flex-col overflow-y-auto">
              {items.map((item) => (
                <UploadRow key={item.id} item={item} manager={manager} />
              ))}
            </ul>
            <p className="border-t border-border pt-3 text-small text-fg-muted">
              This list shows the transfer only. After a file is uploaded, Orbyte processes it in
              the background; follow that in the Knowledge Base.
            </p>
          </>
        ) : null}
        <DialogFooter className="justify-between sm:items-center sm:justify-between">
          <p className="text-small text-fg-muted">Closing this dialog doesn&apos;t stop uploads.</p>
          <div className="flex gap-2">
            {finished ? (
              <Button variant="ghost" onClick={() => manager.clearFinished()}>
                Clear finished
              </Button>
            ) : null}
            <Button variant="primary" onClick={() => onOpenChange(false)}>
              Done
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The transfer state of one file, as shown at the edge of its row. */
const UPLOAD_STATE_LABEL: Record<UploadItem["state"], string> = {
  queued: "Queued",
  checking: "Checking",
  uploading: "Sending",
  uploaded: "Uploaded",
  failed: "Failed",
  rejected: "Rejected",
  cancelled: "Cancelled",
};

function UploadRow({ item, manager }: { item: UploadItem; manager: UploadManager }) {
  const percent = Math.round(item.progress * 100);
  const active = item.state === "queued" || item.state === "uploading" || item.state === "checking";
  return (
    <li className="flex items-center gap-3 py-3">
      <FileText className="size-4 shrink-0 text-fg-subtle" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline justify-between gap-3">
          <span className="truncate text-body text-fg">{item.name}</span>
          <span className="shrink-0 text-caption text-fg-subtle">{formatBytes(item.size)}</span>
        </div>
        {item.state === "uploading" ? (
          <div className="mt-1 flex items-center gap-2">
            <div
              role="progressbar"
              aria-label={`Uploading ${item.name}`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={percent}
              className="h-1 flex-1 overflow-hidden rounded-full bg-surface-hover"
            >
              <div className="h-full bg-fg transition-[width]" style={{ width: `${percent}%` }} />
            </div>
            <span className="tabular w-9 text-right text-caption text-fg-muted">{percent}%</span>
          </div>
        ) : (
          <p
            className={cn(
              "flex items-center gap-1 text-small",
              item.state === "uploaded" && "text-success",
              (item.state === "failed" || item.state === "rejected") && "text-danger",
              (item.state === "queued" ||
                item.state === "checking" ||
                item.state === "cancelled") &&
                "text-fg-muted",
            )}
          >
            {item.state === "uploaded" ? (
              <CheckCircle2 className="size-3.5" aria-hidden="true" />
            ) : null}
            {item.state === "failed" || item.state === "rejected" ? (
              <XCircle className="size-3.5" aria-hidden="true" />
            ) : null}
            {item.state === "uploaded"
              ? "Uploaded · Queued for processing"
              : item.state === "queued"
                ? "Waiting to upload"
                : (item.message ?? "")}
          </p>
        )}
      </div>
      <span
        aria-hidden="true"
        className="label flex w-[88px] shrink-0 items-center justify-end gap-2"
      >
        <span
          className={cn(
            "size-1.5 rounded-full",
            item.state === "uploaded"
              ? "bg-success"
              : item.state === "failed" || item.state === "rejected"
                ? "bg-danger"
                : item.state === "uploading"
                  ? "bg-fg"
                  : "bg-neutral",
          )}
        />
        {item.state === "uploading" ? "Sending" : UPLOAD_STATE_LABEL[item.state]}
      </span>
      {active ? (
        <Button
          variant="ghost"
          size="icon"
          aria-label={`Cancel upload of ${item.name}`}
          onClick={() => manager.cancel(item.id)}
        >
          <X aria-hidden="true" />
        </Button>
      ) : null}
      {item.state === "failed" && item.retryable ? (
        <Button variant="secondary" onClick={() => manager.retry(item.id)}>
          <RotateCw aria-hidden="true" />
          Retry
        </Button>
      ) : null}
    </li>
  );
}
