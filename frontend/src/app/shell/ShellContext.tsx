import { createContext, useContext } from "react";

export interface ShellControls {
  openCommandMenu: () => void;
  openShortcuts: () => void;
  openMobileNav: () => void;
}

export const ShellContext = createContext<ShellControls | null>(null);

export function useShell(): ShellControls {
  const value = useContext(ShellContext);
  if (!value) throw new Error("useShell outside AppShell");
  return value;
}
