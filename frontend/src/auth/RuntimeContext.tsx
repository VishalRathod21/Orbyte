import { createContext, useContext, type ReactNode } from "react";
import type { SessionRuntime } from "./runtime";

const RuntimeContext = createContext<SessionRuntime | null>(null);

export function RuntimeProvider({
  runtime,
  children,
}: {
  runtime: SessionRuntime;
  children: ReactNode;
}) {
  return <RuntimeContext.Provider value={runtime}>{children}</RuntimeContext.Provider>;
}

export function useRuntime(): SessionRuntime {
  const runtime = useContext(RuntimeContext);
  if (!runtime) throw new Error("useRuntime outside RuntimeProvider");
  return runtime;
}

export function useApi() {
  return useRuntime().api;
}
