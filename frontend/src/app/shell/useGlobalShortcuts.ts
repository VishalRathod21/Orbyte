/**
 * Global shortcuts (design-system.md): Cmd/Ctrl+K command menu; `?` shortcuts help; `g` then a
 * letter to navigate; `/` goes to Ask. Everything except Cmd/Ctrl+K is ignored while typing.
 */
import { useEffect, useRef } from "react";

export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    target.getAttribute("role") === "combobox"
  );
}

export interface ShortcutHandlers {
  toggleCommandMenu: () => void;
  showShortcuts: () => void;
  goTo: (key: string) => boolean;
  focusAsk: () => void;
}

const SEQUENCE_TIMEOUT_MS = 1200;

export function useGlobalShortcuts(handlers: ShortcutHandlers): void {
  const ref = useRef(handlers);
  ref.current = handlers;

  useEffect(() => {
    let pendingG = 0;
    const onKeyDown = (event: KeyboardEvent) => {
      const h = ref.current;
      if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        h.toggleCommandMenu();
        return;
      }
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
      if (isTypingTarget(event.target)) return;
      // Modal layers (dialogs, menus) own the keyboard while open.
      if (
        document.querySelector(
          '[role="dialog"][data-state="open"], [role="menu"][data-state="open"]',
        )
      )
        return;
      if (pendingG && Date.now() - pendingG < SEQUENCE_TIMEOUT_MS) {
        pendingG = 0;
        if (h.goTo(event.key.toLowerCase())) event.preventDefault();
        return;
      }
      pendingG = 0;
      if (event.key === "g") {
        pendingG = Date.now();
      } else if (event.key === "?") {
        event.preventDefault();
        h.showShortcuts();
      } else if (event.key === "/") {
        event.preventDefault();
        h.focusAsk();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);
}
