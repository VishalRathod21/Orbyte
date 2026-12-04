import { cn } from "@/lib/cn";

/**
 * The orbital mark: a core, one tilted orbit ring and a satellite. Monochrome (currentColor);
 * the satellite is the single accent.
 */
export function OrbitMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true" focusable="false" className={className}>
      <ellipse
        cx="16"
        cy="16"
        rx="13.5"
        ry="6"
        transform="rotate(-40 16 16)"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        pathLength="100"
        strokeDasharray="86 14"
        strokeDashoffset="-7"
      />
      <circle cx="16" cy="16" r="3.5" fill="currentColor" />
      <circle cx="26.34" cy="7.32" r="2.5" className="fill-accent" />
    </svg>
  );
}

export function Logo({ className, compact = false }: { className?: string; compact?: boolean }) {
  return (
    <span className={cn("inline-flex items-center gap-2 text-fg", className)}>
      <OrbitMark className="size-6 shrink-0" />
      {compact ? (
        <span className="sr-only">Orbyte</span>
      ) : (
        <span className="text-h2 font-semibold">Orbyte</span>
      )}
    </span>
  );
}
