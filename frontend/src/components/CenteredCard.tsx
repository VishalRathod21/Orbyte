import type { ReactNode } from "react";
import { cn } from "@/lib/cn";
import { Logo } from "./Logo";

/**
 * Auth and system pages: a centered card (wireframes.md §1, §7). Standalone pages render their
 * own <main>; inside the app shell (`inShell`) the shell already provides <main>.
 */
export function CenteredCard({
  title,
  description,
  icon,
  children,
  width = 400,
  inShell = false,
}: {
  title: string;
  description?: ReactNode;
  icon?: ReactNode;
  children?: ReactNode;
  width?: 400 | 440;
  inShell?: boolean;
}) {
  if (inShell) {
    return (
      <div className="flex max-w-[520px] flex-col py-12">
        {icon ? <div className="mb-4 text-fg-subtle [&_svg]:size-6">{icon}</div> : null}
        <h1 className="text-title text-fg">{title}</h1>
        {description ? <div className="mt-3 text-body text-fg-muted">{description}</div> : null}
        {children ? <div className="mt-6">{children}</div> : null}
      </div>
    );
  }
  // Outside the shell (sign-in, sign-up, invitation, notices): a split screen. The form stands
  // on the page without a card; beside it, on wide screens, the brand panel in the opposite
  // palette carries one statement. On phones the form stands alone under the mark.
  return (
    <div className="grid min-h-full bg-bg lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)]">
      <aside
        aria-hidden="true"
        className="surface-invert relative hidden flex-col justify-between overflow-hidden p-12 lg:flex xl:p-16"
      >
        <p className="label">Orbyte / Private knowledge workspace</p>
        <p className="max-w-[12ch] text-display-lg text-fg">
          Every answer shows its <span className="text-accent">evidence</span>.
        </p>
        <ol className="flex flex-col border-t border-border">
          {[
            "Answers written only from your documents",
            "Citations that open the exact passage",
            "Review and quarantine before retrieval",
          ].map((line, i) => (
            <li key={line} className="flex items-baseline gap-5 border-b border-border py-3.5">
              <span className="label">0{i + 1}</span>
              <span className="text-body text-fg">{line}</span>
            </li>
          ))}
        </ol>
      </aside>
      <main className="flex items-center justify-center px-5 py-12 sm:px-10">
        <div className={cn("w-full", width === 440 ? "max-w-[440px]" : "max-w-[380px]")}>
          <Logo className="mb-12" />
          {icon ? <div className="mb-4 text-fg-subtle [&_svg]:size-6">{icon}</div> : null}
          <h1 className="text-title text-fg sm:text-[34px] sm:leading-[40px] sm:tracking-[-0.03em]">
            {title}
          </h1>
          {description ? <div className="mt-3 text-body text-fg-muted">{description}</div> : null}
          {children ? <div className="mt-8">{children}</div> : null}
        </div>
      </main>
    </div>
  );
}
