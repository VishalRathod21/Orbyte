/**
 * Drawings for the landing page (G3 landing redesign). Inline SVG and HTML only: no images, no
 * SVG filters or gradients (lighting is done in marketing.css), nothing loaded from elsewhere.
 *
 * - NexusMark: the orbital mark of the logo (identifier kept; the product is Orbyte).
 * - KnowledgeFlow: documents → Nexus → what comes out. Informative; its content is also given as
 *   text (figcaption) and as the ordered list of stages under it.
 * - FacadeArt: a curved building facade caught by warm light, for the closing section. Decoration.
 */
import { BadgeCheck, FileText, Lock, Quote, Search } from "lucide-react";
import { OrbitMark } from "@/components/Logo";
import { cn } from "@/lib/cn";
import { stagger } from "./Reveal";

export function NexusMark({ className }: { className?: string }) {
  return <OrbitMark className={className} />;
}

/* ------------------------------------------------------------------ knowledge flow */

const DOCS = [
  { file: "depot-handbook.md", kind: "MD", state: "Clean" },
  { file: "visitor-policy.md", kind: "MD", state: "Approved" },
  { file: "forklift-safety.md", kind: "MD", state: "Clean" },
  { file: "shift-notes.txt", kind: "TXT", state: "Clean" },
  { file: "price-list.txt", kind: "TXT", state: "Quarantined" },
] as const;

const OUTPUTS = [
  { label: "Relevant passages", icon: Search },
  { label: "Grounded answers", icon: BadgeCheck },
  { label: "Cited sources", icon: Quote },
  { label: "Private and local", icon: Lock },
] as const;

/* Canvas coordinates (px) of the desktop drawing: 680 × 380. */
const ROW_Y = [84, 132, 180, 228, 276];
const OUT_Y = [104, 160, 216, 272];
const CORE = { left: 276, right: 404, y: 190 };

function curve(x1: number, y1: number, x2: number, y2: number) {
  const mid = (x1 + x2) / 2;
  return `M${x1} ${y1} C${mid} ${y1} ${mid} ${y2} ${x2} ${y2}`;
}

export function KnowledgeFlow() {
  return (
    <figure className="mk-flow">
      <figcaption className="sr-only">
        Diagram: five documents in a workspace flow into Orbyte, which screens, splits and indexes
        them. A quarantined document is kept out. From Orbyte come relevant passages, answers
        grounded in them, the sources each answer cites, and all of it stays private and local.
      </figcaption>
      <div aria-hidden="true" className="mk-flow-canvas">
        <svg className="mk-flow-lines" viewBox="0 0 680 380" focusable="false">
          {DOCS.map((doc, i) => {
            const y = ROW_Y[i] ?? 0;
            return doc.state === "Quarantined" ? (
              <path key={`in-${y}`} d={`M208 ${y} L242 ${y}`} className="mk-flow-cut" />
            ) : (
              <path
                key={`in-${y}`}
                d={curve(208, y, CORE.left, CORE.y + (i - 2) * 9)}
                pathLength={1}
                style={stagger(i)}
                className="mk-draw mk-flow-line"
              />
            );
          })}
          {OUT_Y.map((y, i) => (
            <path
              key={`out-${y}`}
              d={curve(CORE.right, CORE.y + (i - 1.5) * 10, 492, y)}
              pathLength={1}
              style={stagger(i + 5)}
              className="mk-draw mk-flow-line"
            />
          ))}
          <path d="M246 270 l10 12 M256 270 l-10 12" className="mk-flow-x" />
        </svg>

        <div className="mk-flow-docs">
          <p className="label px-3 pb-2 pt-3">Your documents</p>
          <ul>
            {DOCS.map((doc) => (
              <li key={doc.file} className="mk-flow-doc">
                <FileText
                  className={cn(
                    "size-3.5 shrink-0",
                    doc.state === "Quarantined" ? "text-fg-subtle" : "text-accent",
                  )}
                />
                <span
                  className={cn(
                    "truncate font-mono text-caption font-normal",
                    doc.state === "Quarantined" ? "text-fg-subtle line-through" : "text-fg",
                  )}
                >
                  {doc.file}
                </span>
                <span className="label ml-auto">{doc.kind}</span>
              </li>
            ))}
          </ul>
          <p className="label border-t border-border px-3 py-2.5 normal-case tracking-normal">
            Markdown and plain text
          </p>
        </div>

        <div className="mk-flow-core">
          <NexusMark className="mk-flow-n" />
          <span className="mk-flow-word">ORBYTE</span>
        </div>
        <p className="label mk-flow-note mk-flow-note-in">Screen · split · index</p>
        <p className="label mk-flow-note mk-flow-note-out">Retrieve · answer · cite</p>
        <p className="label mk-flow-note mk-flow-note-cut">Quarantined: never retrieved</p>

        <ul className="mk-flow-out">
          {OUTPUTS.map((out) => (
            <li key={out.label} className="mk-flow-pill">
              <out.icon className="size-4 shrink-0 text-accent" />
              <span className="text-small font-medium text-fg">{out.label}</span>
            </li>
          ))}
        </ul>
      </div>
    </figure>
  );
}

/* ------------------------------------------------------------------ facade */

type Point = readonly [number, number];

function quad(a: Point, c: Point, b: Point, t: number): Point {
  const u = 1 - t;
  return [
    u * u * a[0] + 2 * u * t * c[0] + t * t * b[0],
    u * u * a[1] + 2 * u * t * c[1] + t * t * b[1],
  ];
}

/* The facade is a ruled surface: straight fins between a low curve and a high one. */
const BOTTOM = [
  [150, 440],
  [430, 448],
  [700, 330],
] as const satisfies readonly [Point, Point, Point];
const TOP = [
  [20, 360],
  [250, 40],
  [700, -10],
] as const satisfies readonly [Point, Point, Point];
const FINS = 46;

const fins = Array.from({ length: FINS + 1 }, (_, i) => {
  const t = i / FINS;
  return { t, from: quad(...BOTTOM, t), to: quad(...TOP, t) };
});

/* A few lit windows between the fins, in a fixed pattern (no randomness between renders). */
const LIGHTS = [6, 9, 10, 14, 17, 18, 22, 25, 29, 30, 33, 37, 38, 41].flatMap((i) =>
  [0.22, 0.4, 0.58].filter((_, k) => (i + k) % 3 !== 0).map((s) => ({ i, s })),
);

export function FacadeArt({ className }: { className?: string }) {
  const edge = (pts: readonly [Point, Point, Point]) =>
    `M${pts[0][0]} ${pts[0][1]} Q${pts[1][0]} ${pts[1][1]} ${pts[2][0]} ${pts[2][1]}`;
  return (
    <svg
      viewBox="0 0 700 440"
      preserveAspectRatio="xMaxYMid slice"
      aria-hidden="true"
      focusable="false"
      className={className}
    >
      {fins.map(({ t, from, to }) => (
        <line
          key={t}
          x1={from[0]}
          y1={from[1]}
          x2={to[0]}
          y2={to[1]}
          className="mk-fin"
          style={{ opacity: 0.18 + 0.55 * t }}
        />
      ))}
      {LIGHTS.map(({ i, s }) => {
        const a = fins[i];
        const b = fins[i + 1];
        if (!a || !b) return null;
        const at = (p: Point, q: Point) => [p[0] + (q[0] - p[0]) * s, p[1] + (q[1] - p[1]) * s];
        const [x1, y1] = at(a.from, a.to);
        const [x2, y2] = at(b.from, b.to);
        return (
          <line key={`${i}-${s}`} x1={x1} y1={y1} x2={x2} y2={y2} className="mk-window-light" />
        );
      })}
      <path d={edge(TOP)} className="mk-roof-glow" />
      <path d={edge(TOP)} className="mk-roof" />
      <path d={edge(BOTTOM)} className="mk-fin" />
    </svg>
  );
}
