/**
 * Page header, 56 px (information-architecture.md): breadcrumb on the left, the last segment is
 * the page title (h1); the workspace is not repeated (it lives in the switcher).
 */
import { Menu, Search } from "lucide-react";
import { useEffect } from "react";
import { Link, useMatches } from "react-router";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import { useShell } from "./ShellContext";

export interface Crumb {
  label: string;
  /** Relative to /w/:slug; omitted for the current page. */
  to?: string;
}

export interface RouteHandle {
  crumbs?: Crumb[];
}

export function useCrumbs(): Crumb[] {
  const matches = useMatches();
  const match = matches.findLast((m) => (m.handle as RouteHandle | undefined)?.crumbs);
  return (match?.handle as RouteHandle | undefined)?.crumbs ?? [];
}

export function Header({ showMenuButton }: { showMenuButton: boolean }) {
  const { me } = useCurrentSession();
  const { openCommandMenu, openMobileNav } = useShell();
  const crumbs = useCrumbs();
  const title = crumbs.at(-1)?.label ?? "Orbyte";
  const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

  useEffect(() => {
    document.title = `${title} · ${me.tenant.name} · Orbyte`;
  }, [title, me.tenant.name]);

  return (
    <header className="flex h-[76px] shrink-0 items-center gap-3 bg-transparent px-4 sm:px-6 lg:px-12">
      {showMenuButton ? (
        <Button variant="ghost" size="icon" onClick={openMobileNav} aria-label="Open navigation">
          <Menu aria-hidden="true" />
        </Button>
      ) : null}
      <nav aria-label="Breadcrumb" className="min-w-0 flex-1">
        <ol className="flex min-w-0 items-center gap-2">
          {crumbs.slice(0, -1).map((crumb) => (
            <li key={crumb.label} className="label flex items-center gap-2">
              {crumb.to !== undefined ? (
                <Link
                  to={crumb.to ? `/w/${me.tenant.slug}/${crumb.to}` : `/w/${me.tenant.slug}`}
                  className="hover:text-fg"
                >
                  {crumb.label}
                </Link>
              ) : (
                <span>{crumb.label}</span>
              )}
              <span aria-hidden="true">/</span>
            </li>
          ))}
          <li className="min-w-0">
            <h1 className="truncate text-h1 text-fg sm:text-title" aria-current="page">
              {title}
            </h1>
          </li>
        </ol>
      </nav>
      <Button
        variant="secondary"
        onClick={openCommandMenu}
        aria-label="Open command menu"
        className="gap-2 border-border text-fg-muted"
      >
        <Search aria-hidden="true" />
        <span className="hidden sm:inline">Search</span>
        <kbd className="hidden font-mono text-caption text-fg-subtle sm:inline">
          {isMac ? "⌘K" : "Ctrl K"}
        </kbd>
      </Button>
    </header>
  );
}
