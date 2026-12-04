/**
 * Ask state for the current workspace, mounted in the app shell so a pending answer and the
 * session's questions survive moving between pages. Everything here is React and module memory:
 * it is dropped when the workspace changes or the shell unmounts (sign-out), and never persisted.
 */
import { useQuery } from "@tanstack/react-query";
import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { keys } from "@/api/keys";
import type { ModelList } from "@/api/types";
import { useApi, useRuntime } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import {
  AskSession,
  DEFAULT_OPTIONS,
  type AboutDocument,
  type AskOptions,
  type Turn,
} from "./askSession";

interface AskContextValue {
  session: AskSession;
  turns: readonly Turn[];
  pending: Turn | null;
  /** Composer state, kept in memory while the user visits other pages. */
  draft: string;
  setDraft: (text: string) => void;
  options: AskOptions;
  setOptions: (patch: Partial<AskOptions>) => void;
  about: AboutDocument | null;
  setAbout: (about: AboutDocument | null) => void;
}

const AskContext = createContext<AskContextValue | null>(null);

export function useAsk(): AskContextValue {
  const value = useContext(AskContext);
  if (!value) throw new Error("useAsk outside AskProvider");
  return value;
}

/** The models this workspace can see. Needs `gateway:use`; other roles use the default model. */
export function useModels() {
  const api = useApi();
  const { me, can } = useCurrentSession();
  const allowed = can("gateway:use");
  const query = useQuery({
    queryKey: keys.models(me.tenant.id),
    queryFn: ({ signal }) => api.get<ModelList>("/v1/llm/models", { signal }),
    enabled: allowed,
    staleTime: 5 * 60_000,
  });
  return { allowed, query };
}

function Inner({ children }: { children: ReactNode }) {
  const runtime = useRuntime();
  const session = useMemo(() => new AskSession(runtime.api), [runtime]);
  useEffect(() => () => session.dispose(), [session]);
  const turns = useSyncExternalStore(session.subscribe, session.getSnapshot);
  const [draft, setDraft] = useState("");
  const [options, setOptionsState] = useState<AskOptions>(DEFAULT_OPTIONS);
  const [about, setAbout] = useState<AboutDocument | null>(null);
  const value = useMemo<AskContextValue>(
    () => ({
      session,
      turns,
      pending: turns.find((t) => t.state === "pending") ?? null,
      draft,
      setDraft,
      options,
      setOptions: (patch) => setOptionsState((current) => ({ ...current, ...patch })),
      about,
      setAbout,
    }),
    [session, turns, draft, options, about],
  );
  return <AskContext.Provider value={value}>{children}</AskContext.Provider>;
}

export function AskProvider({ children }: { children: ReactNode }) {
  const { me } = useCurrentSession();
  // Keyed by workspace: switching workspace remounts and forgets every question and draft.
  return <Inner key={me.tenant.id}>{children}</Inner>;
}
