/**
 * Shared pieces of the landing page's product illustrations (G2.20, G3.3-L, G3.6), in the app's
 * own design language: trust badges, marked evidence, citation chips, and the Knowledge Base
 * list of the sample workspace.
 *
 * They are illustrations. They call no API and hold no real data (the workspace, documents and
 * text are invented). Since G3.6 the Ask screen is shown once, in the hero (HeroStage); the large
 * duplicate specimen that used to sit in the Product section was removed.
 */
import { cn } from "@/lib/cn";
import { stagger } from "./Reveal";

export function TrustBadge({ level }: { level: string }) {
  const tone =
    level === "Flagged"
      ? "bg-warning/12 text-warning"
      : level === "Quarantined"
        ? "bg-danger/10 text-danger"
        : level === "Approved"
          ? "bg-info/12 text-info"
          : "bg-success/12 text-success";
  return <span className={cn("rounded px-1.5 py-0.5 text-caption", tone)}>{level}</span>;
}

/** A passage with the words the answer rests on marked in the evidence colour. */
export function Evidence({ text, mark }: { text: string; mark?: string }) {
  const at = mark ? text.indexOf(mark) : -1;
  if (!mark || at < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, at)}
      <span className="mk-evidence">{mark}</span>
      {text.slice(at + mark.length)}
    </>
  );
}

export function CitationChip({ id, index = 0 }: { id: string; index?: number }) {
  return (
    <span
      style={stagger(index)}
      className="mk-cite ml-1 inline-flex h-5 items-center rounded border border-accent/50 px-1.5 align-baseline font-mono text-caption text-accent"
    >
      {id}
    </span>
  );
}

const LIBRARY = [
  { file: "depot-handbook.md", size: "219 B", trust: "Clean", chunks: 1 },
  { file: "visitor-policy.md", size: "221 B", trust: "Approved", chunks: 1 },
  { file: "forklift-safety.md", size: "198 B", trust: "Clean", chunks: 1 },
  { file: "supplier-notice.md", size: "146 B", trust: "Flagged", chunks: 1 },
] as const;

/** The Knowledge Base list of the same sample workspace: what the answers can draw on. */
export function KnowledgeBasePreview() {
  return (
    <figure>
      <figcaption className="sr-only">
        Illustration with sample data: the Knowledge Base of the sample workspace lists four
        documents, all ready. Three passed screening or were approved; supplier-notice.md was
        flagged for review.
      </figcaption>
      <div
        aria-hidden="true"
        className="overflow-hidden rounded-xl border border-border bg-surface shadow-float"
      >
        <div className="flex h-11 items-center gap-3 border-b border-border px-5">
          <span className="label">Larkspur Logistics</span>
          <span className="label">/</span>
          <span className="label text-fg">Knowledge Base</span>
          <span className="label ml-auto flex items-center gap-2">
            <span className="size-1.5 bg-accent" />
            Sample data
          </span>
        </div>
        <div className="flex items-center gap-6 border-b border-border px-5 pt-3 text-body">
          <span className="border-b-2 border-accent pb-2.5 text-fg">Documents</span>
          <span className="pb-3 text-fg-muted">
            Review{" "}
            <span className="ml-1 rounded bg-warning/12 px-1.5 text-caption text-warning">1</span>
          </span>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[520px] border-collapse text-left">
            <thead>
              <tr className="border-b border-border">
                {["Name", "Status", "Trust", "Chunks"].map((head) => (
                  <th key={head} className="label px-5 py-3 font-medium">
                    {head}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {LIBRARY.map((doc) => (
                <tr key={doc.file} className="border-b border-border last:border-b-0">
                  <td className="px-5 py-3">
                    <span className="block text-body font-medium text-fg">{doc.file}</span>
                    <span className="block text-caption font-normal text-fg-subtle">
                      {doc.size}
                    </span>
                  </td>
                  <td className="px-5 py-3 text-body text-fg-muted">
                    <span className="mr-2 inline-block size-1.5 rounded-full bg-success align-middle" />
                    Ready
                  </td>
                  <td className="px-5 py-3">
                    <TrustBadge level={doc.trust} />
                  </td>
                  <td className="tabular px-5 py-3 text-body text-fg-muted">{doc.chunks}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </figure>
  );
}
