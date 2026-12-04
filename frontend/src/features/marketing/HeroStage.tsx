/**
 * The hero's product stage (G3 landing redesign): the Ask screen of a sample workspace, set at a
 * slight angle in front of the documents it answers from.
 *
 * It is an illustration. It calls no API and holds no real data (the workspace, files and text
 * are invented and labelled as a sample). The window uses the application's own vocabulary:
 * the same navigation, the header search, an answer with citations, the cited passage with its
 * supporting words marked, and the Sources list. Its short sequence (citations, then sources,
 * then the marked evidence) reuses the specimen's CSS in marketing.css and plays once.
 *
 * Screen readers get one description; the drawing itself is hidden from them.
 */
import {
  Activity,
  CornerDownLeft,
  FileText,
  Home,
  Library,
  MessageSquareText,
  RotateCcw,
  Search,
  Settings,
} from "lucide-react";
import { useRef } from "react";
import { cn } from "@/lib/cn";
import { CitationChip, Evidence } from "./ProductPreview";
import { usePlayOnView, stagger } from "./Reveal";

export const HERO_QUESTION = "What are the depot's weekday opening hours?";

const NAVIGATION = [
  { label: "Overview", icon: Home },
  { label: "Ask", icon: MessageSquareText, active: true },
  { label: "Knowledge Base", icon: Library },
  { label: "Activity", icon: Activity },
  { label: "Settings", icon: Settings },
] as const;

const SOURCES = [
  { id: "S1", file: "depot-handbook.md", where: "Passage 1", match: "0.84", cited: true },
  { id: "S2", file: "visitor-policy.md", where: "Passage 2", match: "0.71", cited: true },
] as const;

const PASSAGE =
  "The Larkspur depot opens at 07:30 on weekdays and closes at 18:00. Deliveries are accepted until 17:00.";

/** A file lying behind the window: the kind of document the answer is drawn from. */
function FileCard({ name, meta, className }: { name: string; meta: string; className: string }) {
  return (
    <div className={cn("mk-file", className)}>
      <span className="mk-file-icon">
        <FileText className="size-4" />
      </span>
      <span className="min-w-0">
        <span className="block truncate text-small font-medium text-fg">{name}</span>
        <span className="label block normal-case tracking-normal">{meta}</span>
      </span>
    </div>
  );
}

/**
 * The light the stage stands in (G3.6): one rim arc, drawn in the scene's own coordinates and
 * behind the window, so it falls onto the product and can never cross the copy or the sections
 * below. Only on wide screens (marketing.css hides it below 1280 px). Like all lighting on the
 * page it is CSS: the stroke is one colour, and its fade along the arc is a CSS mask.
 */
// A dome: it rises from behind the window's upper-left area, arcs over the documents and leaves
// at the right edge (viewBox units of the .mk-rim box, see marketing.css).
const RIM_PATH = "M 2 94 C 14 54, 40 36, 100 32";

function Rim() {
  return (
    <svg className="mk-rim" viewBox="0 0 100 100" preserveAspectRatio="none" focusable="false">
      <path className="mk-rim-glow" d={RIM_PATH} vectorEffect="non-scaling-stroke" />
      <path className="mk-rim-line" d={RIM_PATH} pathLength={1} vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

export function HeroStage() {
  const ref = useRef<HTMLDivElement>(null);
  const replay = usePlayOnView(ref);
  return (
    <figure className="mk-stage">
      <figcaption className="sr-only">
        Illustration of Orbyte with sample data: the Ask screen of a workspace called Larkspur
        Logistics. The question “{HERO_QUESTION}” is answered: the depot opens at 07:30 on weekdays
        and closes at 18:00, and visitors sign in at the north gate. The answer carries two
        citations; the cited passage from depot-handbook.md is shown with the supporting words
        highlighted, and the Sources list names the three passages that were retrieved.
      </figcaption>

      <div aria-hidden="true" className="mk-scene">
        <Rim />
        <FileCard className="mk-file-a" name="depot-handbook.md" meta="Markdown · 219 B" />
        <FileCard className="mk-file-b" name="visitor-policy.md" meta="Markdown · 221 B" />

        <div ref={ref} className="mk-window mk-preview" data-testid="hero-window">
          {/* Workspace navigation: the application's own sidebar. */}
          <div className="mk-win-nav">
            <div className="flex items-center gap-2 px-2 pb-4 pt-1">
              <span className="grid size-6 place-items-center rounded bg-surface-raised font-mono text-caption text-fg">
                L
              </span>
              <span className="truncate text-small font-medium text-fg">Larkspur Logistics</span>
            </div>
            {NAVIGATION.map((item) => (
              <span
                key={item.label}
                className={cn(
                  "flex h-8 items-center gap-2.5 rounded px-2 text-small",
                  "active" in item
                    ? "bg-surface-hover text-fg shadow-[inset_2px_0_0_rgb(var(--accent))]"
                    : "text-fg-muted",
                )}
              >
                <item.icon className="size-3.5 shrink-0" />
                <span className="truncate">{item.label}</span>
              </span>
            ))}
            <span className="label mt-auto flex items-center gap-2 px-2 pt-6">
              <span className="size-1.5 rounded-full bg-success" />
              Local inference
            </span>
          </div>

          {/* The Ask page itself, on the opposite surface so it reads as the lit screen. */}
          <div className="mk-win-main surface-invert">
            <div className="flex items-center gap-3 border-b border-border px-5 py-3">
              <span className="text-[17px] font-semibold tracking-[-0.02em] text-fg">Ask</span>
              <span className="label ml-2 flex items-center gap-1.5">
                <span className="size-1.5 bg-accent" />
                Sample data
              </span>
              <span className="ml-auto inline-flex h-7 items-center gap-2 rounded border border-border px-2.5 text-caption text-fg-muted">
                <Search className="size-3.5" />
                Search
                <span className="font-mono text-fg-subtle">Ctrl K</span>
              </span>
            </div>

            <div className="px-5 pb-4 pt-4">
              <p className="mk-turn text-[15px] font-semibold leading-6 tracking-[-0.01em] text-fg">
                {HERO_QUESTION}
              </p>
              <p className="mk-answer mt-2 text-[14px] leading-6 text-fg">
                The depot opens at 07:30 on weekdays and closes at{" "}
                <span className="whitespace-nowrap">
                  18:00
                  <CitationChip id="S1" index={0} />.
                </span>{" "}
                Visitors sign in at the north{" "}
                <span className="whitespace-nowrap">
                  gate
                  <CitationChip id="S2" index={1} />.
                </span>
              </p>
              <p className="mk-meta mt-2 text-caption font-normal text-fg-muted">
                Fast (local) · local inference · 2 cited · 3 retrieved
              </p>

              <div className="mk-source mk-source-cited mt-4 rounded-lg border border-l-2 border-border border-l-accent bg-surface px-3 py-2.5">
                <div className="flex items-center gap-2">
                  <span className="rounded border border-accent/50 px-1 font-mono text-caption text-accent">
                    S1
                  </span>
                  <span className="truncate text-caption text-fg">depot-handbook.md</span>
                  <span className="label ml-auto normal-case tracking-normal">Passage 1</span>
                </div>
                <p className="mt-1.5 text-caption font-normal leading-[18px] text-fg-muted">
                  <Evidence text={PASSAGE} mark="opens at 07:30 on weekdays and closes at 18:00" />
                </p>
              </div>

              <p className="label mt-4">Sources · 2 cited of 3 retrieved</p>
              <ul className="mk-win-sources mt-2 grid gap-2">
                {SOURCES.map((source, i) => (
                  <li
                    key={source.id}
                    style={stagger(i)}
                    className={cn(
                      "mk-source rounded-lg border bg-surface px-2.5 py-2",
                      source.cited ? "mk-source-cited border-accent/40" : "border-border",
                    )}
                  >
                    <span className="flex items-center gap-1.5">
                      <FileText
                        className={cn(
                          "size-3.5 shrink-0",
                          source.cited ? "text-accent" : "text-fg-subtle",
                        )}
                      />
                      <span className="truncate text-caption text-fg">{source.file}</span>
                    </span>
                    <span className="mt-1 flex items-center gap-1.5 text-caption font-normal text-fg-subtle">
                      {source.where} · {source.match}
                    </span>
                  </li>
                ))}
              </ul>

              <div className="mt-4 flex items-center gap-2 rounded-lg border border-border-strong/50 bg-bg px-3 py-2">
                <span className="truncate text-caption font-normal text-fg-subtle">
                  Ask about your documents…
                </span>
                <span className="ml-auto inline-flex h-6 items-center gap-1 rounded bg-accent px-2 text-caption text-accent-fg">
                  Ask <CornerDownLeft className="size-3" />
                </span>
              </div>
            </div>
          </div>
        </div>

        <div className="mk-floor" />
      </div>

      {/* Visible honesty note and the sequence's Replay (moved here from the Product section). */}
      <div className="mk-stage-caption text-small text-fg-subtle">
        <span>Illustration with sample data, built from the real interface.</span>
        <button
          type="button"
          onClick={replay}
          className="mk-replay inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg"
        >
          <RotateCcw className="size-3.5" aria-hidden="true" />
          Replay
        </button>
      </div>
    </figure>
  );
}
