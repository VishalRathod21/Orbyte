/**
 * The aerial opening (design workstream): a dark landscape of contour lines seen from a drone,
 * gliding forward once and settling, with a few orange beacons where evidence was found.
 *
 * - Decorative only (aria-hidden). Generated here, deterministically, as plain SVG strokes: no
 *   images, no SVG gradients (house rule); the horizon fade is a CSS mask.
 * - Motion is one slow pass (marketing.css, .mk-aerial-plane), never a loop; under reduced motion
 *   the terrain is drawn in its final position.
 */
import { cn } from "@/lib/cn";

const W = 1600;
const H = 900;

interface Hill {
  cx: number;
  cy: number;
  height: number;
  sx: number;
  sy: number;
}

// Ridges and valleys of the landscape (fixed, so every render is identical).
const HILLS: Hill[] = [
  { cx: 260, cy: 520, height: 120, sx: 170, sy: 140 },
  { cx: 640, cy: 330, height: 150, sx: 220, sy: 120 },
  { cx: 1010, cy: 610, height: 170, sx: 200, sy: 170 },
  { cx: 1340, cy: 300, height: 110, sx: 180, sy: 110 },
  { cx: 1480, cy: 720, height: 90, sx: 150, sy: 130 },
  { cx: 420, cy: 140, height: 70, sx: 160, sy: 90 },
];

/** Beacons sit on hill tops: where the "evidence" is. */
const BEACONS = HILLS.filter((_, i) => i === 2 || i === 4);

function elevation(x: number, y: number): number {
  let h = 0;
  for (const hill of HILLS) {
    const dx = (x - hill.cx) / hill.sx;
    const dy = (y - hill.cy) / hill.sy;
    h += 1.1 * hill.height * Math.exp(-(dx * dx + dy * dy) / 2);
  }
  // A long, low swell so the flat ground is never perfectly flat.
  return h + 14 * Math.sin(x / 210 + y / 380) + 8 * Math.sin(x / 97 - y / 150);
}

/** One scan line across the terrain: the ground at row `y`, lifted by its elevation. */
function scanLine(y: number): string {
  const step = 12;
  let d = "";
  for (let x = 0; x <= W; x += step) {
    const lifted = y - elevation(x, y);
    d += `${x === 0 ? "M" : "L"}${x} ${lifted.toFixed(1)}`;
  }
  return d;
}

const LINES = Array.from({ length: 128 }, (_, i) => {
  const y = 40 + i * 6.8;
  return { y, d: scanLine(y), major: i % 8 === 0 };
});

const beaconPoint = (hill: Hill) => ({ x: hill.cx, y: hill.cy - elevation(hill.cx, hill.cy) });

export function AerialField({
  className,
  variant = "hero",
}: {
  className?: string;
  variant?: "hero" | "close";
}) {
  return (
    <div aria-hidden="true" className={cn("mk-aerial", `mk-aerial--${variant}`, className)}>
      <div className="mk-aerial-plane">
        <svg
          viewBox={`0 0 ${W} ${H}`}
          preserveAspectRatio="xMidYMid slice"
          className="mk-aerial-svg"
        >
          <g className="mk-aerial-lines" fill="none">
            {LINES.map((line) => (
              <path key={line.y} d={line.d} className={line.major ? "is-major" : undefined} />
            ))}
          </g>
          {variant === "hero" ? (
            <g className="mk-aerial-beacons">
              {BEACONS.map((hill, i) => {
                const p = beaconPoint(hill);
                return (
                  <g key={i} className="mk-beacon" style={{ animationDelay: `${1.2 + i * 0.6}s` }}>
                    <circle cx={p.x} cy={p.y} r="13" className="mk-beacon-ring" />
                    <circle cx={p.x} cy={p.y} r="5.5" className="mk-beacon-halo" />
                    <circle cx={p.x} cy={p.y} r="2.2" className="mk-beacon-core" />
                  </g>
                );
              })}
            </g>
          ) : null}
        </svg>
      </div>
      <div className="mk-aerial-haze" />
    </div>
  );
}
