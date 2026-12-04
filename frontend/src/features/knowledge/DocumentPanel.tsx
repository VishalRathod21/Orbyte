/**
 * D3 Document detail: a right-side panel (480 px; full width on small screens) driven by the URL
 * `/w/:slug/knowledge/:documentId`, so browser Back closes it and links are shareable.
 *
 * Only metadata the API returns is shown. There is no content or chunk endpoint (BD-3): the
 * Preview section says so instead of inventing a preview, and is the slot where one will go.
 */
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { Copy, FileQuestion, X } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import { isApiError } from "@/api/errors";
import type { DocumentOut, IndexStatusOut } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button, buttonVariants } from "@/components/ui/button";
import { EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { formatBytes } from "@/lib/documentFiles";
import { absoluteTime, plural, shorten } from "@/lib/format";
import { useDocument, useIndexStatus } from "./queries";
import { IngestionStatusLabel, ingestionErrorText, TrustBadge } from "./status";
import type { DocumentActions } from "./useDocumentActions";

const INDEX_STATE: Record<string, { label: string; note: string }> = {
  complete: { label: "Complete", note: "Every stored chunk has a vector." },
  partial: { label: "Partial", note: "Some vectors are missing. Re-index to rebuild them." },
  missing: { label: "Missing", note: "No vectors found. Re-index to rebuild them." },
  excess: { label: "Excess", note: "More vectors than chunks. Re-index to clean up." },
  not_indexed: { label: "Not indexed", note: "This document hasn't finished processing." },
  unavailable: { label: "Unavailable", note: "The search index can't be reached right now." },
};

function Section({
  title,
  action,
  children,
}: {
  title: string;
  action?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="border-t border-border py-7">
      <div className="mb-4 flex min-h-8 items-center justify-between gap-2">
        <h3 className={title === "Danger zone" ? "label text-danger" : "label"}>{title}</h3>
        {action}
      </div>
      {children}
    </section>
  );
}

function Facts({ rows }: { rows: Array<[string, ReactNode]> }) {
  return (
    <dl className="grid grid-cols-[7.5rem_minmax(0,1fr)] gap-x-6 gap-y-2.5 text-body">
      {rows.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-fg-muted">{label}</dt>
          <dd className="min-w-0 break-words text-fg">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function DocumentPanel({
  documentId,
  actions,
  onClose,
}: {
  documentId: string;
  actions: DocumentActions;
  onClose: () => void;
}) {
  const query = useDocument(documentId);
  const doc = query.data;
  const notFound = isApiError(query.error) && query.error.status === 404;
  // A malformed id in the URL is a 422 from the API: the same "not found" for the user.
  const invalid = isApiError(query.error) && query.error.status === 422;

  return (
    <DialogPrimitive.Root open onOpenChange={(open) => !open && onClose()}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="nx-overlay fixed inset-0 z-40 bg-black/60" />
        <DialogPrimitive.Content
          aria-describedby={undefined}
          className="nx-panel fixed inset-y-0 right-0 z-40 flex w-full flex-col border-l border-border bg-bg shadow-float sm:max-w-[520px]"
        >
          <header className="flex items-start justify-between gap-4 px-6 pb-7 pt-6 sm:px-8 sm:pt-8">
            <div className="min-w-0">
              <p className="label mb-3">Document</p>
              <DialogPrimitive.Title className="break-words text-[24px] font-semibold leading-[30px] tracking-[-0.025em] text-fg">
                {doc ? doc.filename : notFound || invalid ? "Document not found" : "Document"}
              </DialogPrimitive.Title>
              {doc ? (
                <div className="mt-3 flex flex-wrap items-center gap-3">
                  <TrustBadge doc={doc} />
                  <IngestionStatusLabel doc={doc} />
                </div>
              ) : null}
            </div>
            <DialogPrimitive.Close
              aria-label="Close details"
              className="rounded p-1.5 text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg"
            >
              <X className="size-4" aria-hidden="true" />
            </DialogPrimitive.Close>
          </header>
          <div className="flex-1 overflow-y-auto px-6 pb-10 sm:px-8">
            {doc ? (
              <DocumentBody doc={doc} actions={actions} />
            ) : notFound || invalid ? (
              <EmptyState
                icon={<FileQuestion />}
                title="This document doesn't exist"
                body="It may have been deleted, or the link is wrong."
                primary={
                  <Button variant="secondary" onClick={onClose}>
                    Back to documents
                  </Button>
                }
              />
            ) : query.isError ? (
              <ErrorState
                title="Couldn't load this document"
                error={query.error}
                onRetry={() => void query.refetch()}
              />
            ) : (
              <LoadingRegion label="Loading document">
                <div className="flex flex-col gap-3 py-4">
                  <Skeleton className="h-4 w-2/3" />
                  <Skeleton className="h-4 w-1/2" />
                  <Skeleton className="h-4 w-3/4" />
                </div>
              </LoadingRegion>
            )}
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

function DocumentBody({ doc, actions }: { doc: DocumentOut; actions: DocumentActions }) {
  const { me } = useCurrentSession();
  const toast = useToast();
  const can = actions.available(doc);
  const busy = actions.busy.has(doc.id);
  const [indexRequested, setIndexRequested] = useState(false);
  const index = useIndexStatus(doc.id, indexRequested);
  const ingestion = doc.ingestion;
  const trust = doc.trust;

  const uploader =
    doc.created_by_type === "api_key"
      ? "An API key"
      : doc.created_by === me.user.id
        ? "You"
        : "A workspace member";

  const copy = (value: string, what: string) =>
    void navigator.clipboard?.writeText(value).then(
      () => toast({ title: `${what} copied.`, tone: "success" }),
      () => toast({ title: `Couldn't copy the ${what.toLowerCase()}.`, tone: "error" }),
    );

  return (
    <>
      <Section title="Summary">
        <Facts
          rows={[
            ["Type", doc.content_type],
            ["Size", formatBytes(doc.size_bytes)],
            [
              "SHA-256",
              <span key="sha" className="inline-flex items-center gap-1.5">
                <span className="font-mono text-mono">{shorten(doc.content_sha256)}</span>
                <button
                  type="button"
                  aria-label="Copy SHA-256"
                  className="rounded p-0.5 text-fg-muted hover:text-fg"
                  onClick={() => copy(doc.content_sha256, "SHA-256")}
                >
                  <Copy className="size-3.5" aria-hidden="true" />
                </button>
              </span>,
            ],
            ["Uploaded by", uploader],
            [
              "Uploaded",
              <time key="t" dateTime={doc.created_at}>
                {absoluteTime(doc.created_at)}
              </time>,
            ],
            [
              "Document ID",
              <span key="id" className="inline-flex items-center gap-1.5">
                <span className="font-mono text-mono">{shorten(doc.id)}</span>
                <button
                  type="button"
                  aria-label="Copy document ID"
                  className="rounded p-0.5 text-fg-muted hover:text-fg"
                  onClick={() => copy(doc.id, "Document ID")}
                >
                  <Copy className="size-3.5" aria-hidden="true" />
                </button>
              </span>,
            ],
          ]}
        />
      </Section>

      <Section
        title="Processing"
        action={
          can.retry ? (
            <Button variant="secondary" loading={busy} onClick={() => actions.retry(doc)}>
              Retry processing
            </Button>
          ) : undefined
        }
      >
        {ingestion ? (
          <>
            <Facts
              rows={[
                ["Status", <IngestionStatusLabel key="s" doc={doc} />],
                ["Attempts", ingestion.attempts],
                ["Chunks", ingestion.chunk_count ?? "—"],
                ["Last update", absoluteTime(ingestion.updated_at)],
              ]}
            />
            {ingestion.status === "failed" ? (
              <p className="mt-2 text-small text-danger">
                {ingestionErrorText(ingestion.error_code)}
              </p>
            ) : null}
          </>
        ) : (
          <p className="text-body text-fg-muted">No processing record for this document.</p>
        )}
      </Section>

      <Section
        title="Index"
        action={
          <div className="flex gap-2">
            <Button
              variant="secondary"
              loading={index.isFetching}
              onClick={() => (indexRequested ? void index.refetch() : setIndexRequested(true))}
            >
              Check index
            </Button>
            {can.reindex ? (
              <Button variant="secondary" loading={busy} onClick={() => actions.reindex(doc)}>
                Re-index
              </Button>
            ) : null}
          </div>
        }
      >
        <IndexResult data={index.data} error={index.error} requested={indexRequested} />
        {!can.reindex && ingestion?.status !== "ready" ? (
          <p className="mt-2 text-small text-fg-muted">
            Re-index is available when processing is complete.
          </p>
        ) : null}
      </Section>

      <Section title="Trust">
        {trust ? (
          <>
            <Facts
              rows={[
                ["Level", <TrustBadge key="b" doc={doc} />],
                [
                  "Screened",
                  `${absoluteTime(trust.screened_at)} by ${trust.screened_by === "reindex" ? "re-index" : "ingestion"} (${trust.screening_version})`,
                ],
                ["Findings", plural(trust.instruction_findings, "instruction-like sentence")],
                ["Flagged chunks", trust.flagged_chunks],
                ...(trust.superseded
                  ? ([["Note", "Marked superseded"]] as Array<[string, ReactNode]>)
                  : []),
                ["Reviewed", trust.reviewed_at ? absoluteTime(trust.reviewed_at) : "Not reviewed"],
              ]}
            />
            {can.approve || can.quarantine ? (
              <div className="mt-3 flex gap-2">
                {can.approve ? (
                  <Button
                    variant="secondary"
                    disabled={busy}
                    onClick={() => actions.requestTrust(doc, "approve")}
                  >
                    Approve…
                  </Button>
                ) : null}
                {can.quarantine ? (
                  <Button
                    variant="danger"
                    disabled={busy}
                    onClick={() => actions.requestTrust(doc, "quarantine")}
                  >
                    Quarantine…
                  </Button>
                ) : null}
              </div>
            ) : null}
            {trust.level === "quarantined" ? (
              <p className="mt-2 text-small text-fg-muted">
                Excluded from all answers while quarantined.
              </p>
            ) : null}
          </>
        ) : (
          <p className="text-body text-fg-muted">
            {ingestion?.status === "ready"
              ? "Not screened yet. Re-index this document to screen it."
              : "Screening happens when processing completes."}
          </p>
        )}
      </Section>

      <Section title="Preview">
        <p className="text-body text-fg-muted">
          Previewing document text isn&apos;t available yet.
        </p>
        <Link
          to={`/w/${me.tenant.slug}/ask?about=${doc.id}`}
          className={buttonVariants({ variant: "secondary", className: "mt-3" })}
        >
          Ask about this document
        </Link>
      </Section>

      {can.remove ? (
        <Section title="Danger zone">
          <Button variant="danger" disabled={busy} onClick={() => actions.requestDelete(doc)}>
            Delete document…
          </Button>
        </Section>
      ) : null}
    </>
  );
}

function IndexResult({
  data,
  error,
  requested,
}: {
  data: IndexStatusOut | undefined;
  error: unknown;
  requested: boolean;
}) {
  if (error && !data) {
    return <ErrorState title="Couldn't check the index" error={error} />;
  }
  if (!data) {
    return (
      <p className="text-body text-fg-muted">
        {requested ? "Checking…" : "Compare stored chunks with indexed vectors on demand."}
      </p>
    );
  }
  const state = INDEX_STATE[data.state] ?? { label: data.state, note: "" };
  return (
    <div aria-live="polite">
      <Facts
        rows={[
          ["State", state.label],
          ["Vectors", `${data.indexed_points ?? "—"} of ${data.chunk_count ?? "—"} chunks indexed`],
          ["Embedding model", data.embedding_model ?? "—"],
        ]}
      />
      {state.note ? <p className="mt-2 text-small text-fg-muted">{state.note}</p> : null}
    </div>
  );
}
