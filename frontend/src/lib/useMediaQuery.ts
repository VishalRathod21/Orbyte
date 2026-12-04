import { useCallback, useSyncExternalStore } from "react";

export function useMediaQuery(query: string): boolean {
  const subscribe = useCallback(
    (onChange: () => void) => {
      if (typeof window.matchMedia !== "function") return () => {};
      const list = window.matchMedia(query);
      list.addEventListener("change", onChange);
      return () => list.removeEventListener("change", onChange);
    },
    [query],
  );
  return useSyncExternalStore(subscribe, () =>
    typeof window.matchMedia === "function" ? window.matchMedia(query).matches : true,
  );
}

/**
 * Sidebar mode by width (information-architecture.md, Responsive navigation):
 * ≥1280 expanded; 1024–1279 collapsible (remembered); 768–1023 icon rail; <768 drawer.
 */
export type SidebarMode = "expanded" | "collapsible" | "rail" | "drawer";

export function useSidebarMode(): SidebarMode {
  const xl = useMediaQuery("(min-width: 1280px)");
  const lg = useMediaQuery("(min-width: 1024px)");
  const md = useMediaQuery("(min-width: 768px)");
  if (xl) return "expanded";
  if (lg) return "collapsible";
  if (md) return "rail";
  return "drawer";
}
