import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import { Suspense, useEffect, useMemo, useState } from "react";
import { Outlet, useNavigate } from "react-router";
import { useCurrentSession } from "@/auth/SessionProvider";
import { cn } from "@/lib/cn";
import { readPreference, SIDEBAR_COLLAPSED_KEY, writePreference } from "@/lib/preferences";
import { AskProvider } from "@/features/ask/AskProvider";
import { UploadProvider } from "@/features/knowledge/UploadProvider";
import { useSidebarMode } from "@/lib/useMediaQuery";
import { CommandMenu, preloadPage } from "../pages";
import { Banners } from "./Banners";
import { Header } from "./Header";
import { visibleNav, workspacePath } from "./nav";
import { PageFallback } from "./PageFallback";
import { ShellContext, type ShellControls } from "./ShellContext";
import { ShortcutsDialog } from "./ShortcutsDialog";
import { SidebarContent } from "./Sidebar";
import { useGlobalShortcuts } from "./useGlobalShortcuts";

export function AppShell() {
  const { me, can } = useCurrentSession();
  const navigate = useNavigate();
  const mode = useSidebarMode();
  const [commandOpen, setCommandOpen] = useState(false);
  const [commandUsed, setCommandUsed] = useState(false);
  if (commandOpen && !commandUsed) setCommandUsed(true);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [collapsedPref, setCollapsedPref] = useState(
    () => readPreference(SIDEBAR_COLLAPSED_KEY) === "1",
  );
  const collapsed = mode === "rail" || (mode === "collapsible" && collapsedPref);

  useEffect(() => {
    // Ctrl+K should open at once: fetch the command menu after the first page has settled.
    const timer = window.setTimeout(() => preloadPage("commandMenu"), 1500);
    return () => window.clearTimeout(timer);
  }, []);

  const controls = useMemo<ShellControls>(
    () => ({
      openCommandMenu: () => setCommandOpen(true),
      openShortcuts: () => setShortcutsOpen(true),
      openMobileNav: () => setMobileOpen(true),
    }),
    [],
  );

  useGlobalShortcuts({
    toggleCommandMenu: () => setCommandOpen((open) => !open),
    showShortcuts: () => setShortcutsOpen(true),
    goTo: (key) => {
      const item = visibleNav(can).find((i) => i.key === key);
      if (!item) return false;
      navigate(workspacePath(me.tenant.slug, item.path));
      return true;
    },
    focusAsk: () =>
      navigate(workspacePath(me.tenant.slug, "ask"), { state: { focusComposer: Date.now() } }),
  });

  const toggleCollapse =
    mode === "collapsible"
      ? () =>
          setCollapsedPref((value) => {
            writePreference(SIDEBAR_COLLAPSED_KEY, value ? "0" : "1");
            return !value;
          })
      : undefined;

  return (
    <ShellContext.Provider value={controls}>
      <UploadProvider>
        <AskProvider>
          <div className="flex h-full bg-bg">
            <a
              href="#main"
              className="sr-only z-[70] rounded-md bg-accent px-3 py-2 text-accent-fg focus:not-sr-only focus:fixed focus:left-4 focus:top-4"
            >
              Skip to main content
            </a>
            {mode !== "drawer" ? (
              <aside
                aria-label="Sidebar"
                className={cn(
                  "nx-sidebar shrink-0 border-r border-border",
                  collapsed ? "w-rail" : "w-sidebar",
                )}
              >
                <SidebarContent collapsed={collapsed} onToggleCollapse={toggleCollapse} />
              </aside>
            ) : null}
            <div className="nx-canvas flex min-w-0 flex-1 flex-col">
              <Banners />
              <Header showMenuButton={mode === "drawer"} />
              <main id="main" tabIndex={-1} className="flex-1 overflow-y-auto focus:outline-none">
                <div className="w-full max-w-[1216px] px-4 pb-20 pt-2 sm:px-6 lg:px-12">
                  <Suspense fallback={<PageFallback />}>
                    <Outlet />
                  </Suspense>
                </div>
              </main>
            </div>
          </div>

          {mode === "drawer" ? (
            <DialogPrimitive.Root open={mobileOpen} onOpenChange={setMobileOpen}>
              <DialogPrimitive.Portal>
                <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/60" />
                <DialogPrimitive.Content
                  aria-label="Navigation"
                  className="fixed inset-y-0 left-0 z-50 w-sidebar max-w-[85vw] border-r border-border bg-bg shadow-float"
                >
                  <DialogPrimitive.Title className="sr-only">Navigation</DialogPrimitive.Title>
                  <DialogPrimitive.Description className="sr-only">
                    Main navigation and account menu
                  </DialogPrimitive.Description>
                  <DialogPrimitive.Close
                    aria-label="Close navigation"
                    className="absolute right-2 top-3 z-10 rounded-md p-1 text-fg-muted hover:bg-surface-hover hover:text-fg"
                  >
                    <X className="size-4" aria-hidden="true" />
                  </DialogPrimitive.Close>
                  <SidebarContent collapsed={false} onNavigate={() => setMobileOpen(false)} />
                </DialogPrimitive.Content>
              </DialogPrimitive.Portal>
            </DialogPrimitive.Root>
          ) : null}

          {/* Loaded on first use (and warmed shortly after the shell appears), then kept. */}
          {commandUsed ? (
            <Suspense fallback={null}>
              <CommandMenu
                open={commandOpen}
                onOpenChange={setCommandOpen}
                onShowShortcuts={() => setShortcutsOpen(true)}
              />
            </Suspense>
          ) : null}
          <ShortcutsDialog open={shortcutsOpen} onOpenChange={setShortcutsOpen} />
        </AskProvider>
      </UploadProvider>
    </ShellContext.Provider>
  );
}
