/**
 * Sources of one turn. Passages the answer cites ("Cited in the answer") are kept apart from
 * passages that were only retrieved: retrieved-but-uncited text is never presented as evidence.
 * Every field shown comes from the response's `citations[]`; there are no page numbers and no
 * full text, because the API returns neither (BD-3).
 */
import { ChevronRight, ExternalLink, ShieldAlert } from "lucide-react";
import { useEffect, useRef } from "react";
import { Link } from "react-router";
import { sourceState } from "@/lib/evidence";
import type { CitationOut, QueryResponse } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Badge, type StatusTone } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { isPublicDemo } from "@/lib/publicDemo";
import { answerView, flagNote, splitCitations, TRUST_NOTE } from "./presentation";

const TRUST: Record<string, { label: string; tone: StatusTone }> = {
  clean: { label: "Clean", tone: "success" },
  flagged: { label: "Flagged", tone: "warning" },
  approved: { label: "Approved", tone: "success" },
  unscreened: { label: "Unscreened", tone: "neutral" },
};

function SourceCard({
  citation,
  evidence,
  highlighted,
}: {
  citation: CitationOut;
  evidence: boolean;
  highlighted: boolean;
}) {
  const { me } = useCurrentSession();
  const ref = useRef<HTMLLIElement>(null);
  const state = sourceState((citation as { availability?: string }).availability);
  useEffect(() => {
    if (highlighted) ref.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [highlighted]);
  // A trust value this client doesn't know is shown as such, never as trusted.
  const trust = TRUST[citation.document_trust] ?? {
    label: citation.document_trust,
    tone: "neutral" as const,
  };
  const note = TRUST_NOTE[citation.document_trust] ?? null;
  const truncated = citation.char_end - citation.char_start > citation.excerpt.length;
  const score = Math.max(0, Math.min(1, citation.score));
  return (
    <li
      ref={ref}
      id={`source-${citation.label}`}
      aria-current={highlighted ? "true" : undefined}
      className={cn(
        "border-l-2 py-1 pl-4 transition-colors",
        highlighted ? "border-accent" : evidence ? "border-accent/40" : "border-border",
      )}
    >
      <div className="flex items-start gap-2">
        <span
          className={cn(
            "mt-0.5 rounded px-1.5 font-mono text-caption",
            evidence ? "border border-accent/50 text-accent" : "border border-border text-fg-muted",
          )}
        >
          {citation.label}
        </span>
        <div className="min-w-0 flex-1">
          {state.available ? (
            <Link
              to={`/w/${me.tenant.slug}/knowledge/${citation.document_id}`}
              className="inline-flex max-w-full items-center gap-1 rounded text-body font-medium text-fg hover:underline"
            >
              <span className="truncate">{citation.filename}</span>
              <ExternalLink className="size-3 shrink-0 text-fg-muted" aria-hidden="true" />
              <span className="sr-only">(open document details)</span>
            </Link>
          ) : (
            <span className="block truncate text-body font-medium text-fg-muted">
              {citation.filename}
            </span>
          )}
          <p className="tabular text-caption font-normal text-fg-muted">
            Passage {citation.chunk_index + 1} · characters{" "}
            {citation.char_start.toLocaleString("en")}–{citation.char_end.toLocaleString("en")}
          </p>
        </div>
        <Badge tone={trust.tone}>{trust.label}</Badge>
      </div>
      <blockquote className="mt-2 whitespace-pre-wrap break-words border-l-2 border-border pl-3 text-small text-fg-muted">
        {citation.excerpt ||
          "Passage text is not kept in saved conversations. Open the document to read it."}
        {truncated ? "…" : ""}
      </blockquote>
      <div className="mt-2 flex items-center gap-2 text-caption font-normal text-fg-muted">
        <span>Match</span>
        <span
          role="meter"
          aria-label="Similarity to the question"
          aria-valuemin={0}
          aria-valuemax={1}
          aria-valuenow={Number(score.toFixed(2))}
          className="h-1 w-16 overflow-hidden rounded-full bg-surface-hover"
        >
          <span className="block h-full bg-fg-muted" style={{ width: `${score * 100}%` }} />
        </span>
        <span className="tabular">{citation.score.toFixed(2)}</span>
      </div>
      {state.available ? null : (
        <p className="mt-2 flex gap-1.5 text-small text-fg-muted">
          <ShieldAlert className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden="true" />
          <span>
            <span className="font-medium text-fg">{state.label}.</span> {state.note}
          </span>
        </p>
      )}
      {note || citation.flags.length > 0 ? (
        <ul className="mt-2 flex flex-col gap-1">
          {note ? (
            <li className="flex gap-1.5 text-small text-fg-muted">
              <ShieldAlert className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden="true" />
              {note}
            </li>
          ) : null}
          {citation.flags.map((flag) => (
            <li key={flag} className="flex gap-1.5 text-small text-fg-muted">
              <ShieldAlert className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden="true" />
              {flagNote(flag)}
            </li>
          ))}
        </ul>
      ) : null}
    </li>
  );
}

export function SourcesPanel({
  response,
  highlighted,
}: {
  response: QueryResponse | null;
  highlighted: string | null;
}) {
  if (!response) {
    return (
      <p className="text-body text-fg-muted">
        Sources for an answer appear here: the passages it cites, and what else was found.
      </p>
    );
  }
  const view = answerView(response, { publicDemo: isPublicDemo() });
  const { cited, others } = splitCitations(response);
  const evidence = view.sources === "evidence";
  const { retrieval } = response;
  const highlightInOthers = others.some((c) => c.label === highlighted);
  return (
    <div className="flex flex-col gap-4">
      {evidence ? (
        <section aria-labelledby="sources-cited">
          <h3
            id="sources-cited"
            className="mb-2 text-caption font-medium uppercase tracking-wide text-fg-muted"
          >
            Cited in the answer ({cited.length})
          </h3>
          {cited.length > 0 ? (
            <ul className="flex flex-col gap-2">
              {cited.map((c) => (
                <SourceCard
                  key={c.label}
                  citation={c}
                  evidence
                  highlighted={c.label === highlighted}
                />
              ))}
            </ul>
          ) : (
            <p className="text-body text-fg-muted">
              The answer doesn&apos;t cite any of the passages found. Treat it with caution.
            </p>
          )}
        </section>
      ) : null}
      {others.length > 0 ? (
        evidence ? (
          <details className="group" open={highlightInOthers || undefined}>
            <summary className="flex cursor-pointer list-none items-center gap-1 rounded text-caption font-medium uppercase tracking-wide text-fg-muted hover:text-fg">
              <ChevronRight
                className="size-3.5 transition-transform group-open:rotate-90"
                aria-hidden="true"
              />
              Also retrieved, not cited ({others.length})
            </summary>
            <p className="mb-2 mt-2 text-small text-fg-muted">
              Found for this question but not used by the answer. Not evidence for it.
            </p>
            <ul className="flex flex-col gap-2">
              {others.map((c) => (
                <SourceCard
                  key={c.label}
                  citation={c}
                  evidence={false}
                  highlighted={c.label === highlighted}
                />
              ))}
            </ul>
          </details>
        ) : (
          <section aria-labelledby="sources-retrieved">
            <h3
              id="sources-retrieved"
              className="mb-1 text-caption font-medium uppercase tracking-wide text-fg-muted"
            >
              Retrieved passages ({others.length})
            </h3>
            <p className="mb-2 text-small text-fg-muted">
              These matched the question. No answer was written from them, so they are not evidence
              for anything.
            </p>
            <ul className="flex flex-col gap-2">
              {others.map((c) => (
                <SourceCard
                  key={c.label}
                  citation={c}
                  evidence={false}
                  highlighted={c.label === highlighted}
                />
              ))}
            </ul>
          </section>
        )
      ) : null}
      {response.citations.length === 0 ? (
        <p className="text-body text-fg-muted">No passages were found for this question.</p>
      ) : (
        <p className="text-small text-fg-muted">
          Each card shows the start of a passage. Full document text isn&apos;t available in Orbyte
          yet; open the document for its details.
        </p>
      )}
      <p className="tabular border-t border-border pt-3 text-caption font-normal text-fg-muted">
        Used {retrieval.used} of {retrieval.candidates} retrieved passages ·{" "}
        {retrieval.embedding_model}
      </p>
    </div>
  );
}
