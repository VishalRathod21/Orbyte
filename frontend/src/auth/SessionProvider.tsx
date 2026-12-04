/**
 * Session state for React: bootstrap, the current user and workspace (GET /v1/me), permissions,
 * and reactions to coordinator events (sign-out, expiry, a workspace change in any tab).
 * Mounted inside the router (root layout) so it can navigate.
 */
import { useQuery } from "@tanstack/react-query";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { useNavigate } from "react-router";
import { errorMessage } from "@/api/errors";
import { keys } from "@/api/keys";
import type { MeResponse } from "@/api/types";
import { useToast } from "@/components/ui/toast";
import type { EndReason } from "./coordinator";
import { hasPermission, type Permission } from "./permissions";
import { useRuntime } from "./RuntimeContext";
import type { AccessGrant } from "./tokenStore";

export type SessionPhase = "starting" | "ready" | "unavailable" | "blocked" | "unsupported";

export interface SessionContextValue {
  phase: SessionPhase;
  bootError: unknown;
  retry: () => void;
  takeOver: () => void;
  grant: AccessGrant | null;
  me: MeResponse | undefined;
  meError: unknown;
  meLoading: boolean;
  refetchMe: () => void;
  lastEnd: { reason: EndReason; remote: boolean } | null;
  renewalOk: boolean;
  can: (permission: Permission) => boolean;
  switchWorkspace: (tenantId: string) => Promise<void>;
  logout: () => Promise<void>;
}

const SessionContext = createContext<SessionContextValue | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const runtime = useRuntime();
  const { coordinator, tokens, api } = runtime;
  const navigate = useNavigate();
  const toast = useToast();
  const [phase, setPhase] = useState<SessionPhase>("starting");
  const [bootError, setBootError] = useState<unknown>(null);
  const [attempt, setAttempt] = useState(0);
  const [lastEnd, setLastEnd] = useState<SessionContextValue["lastEnd"]>(null);
  const [renewalOk, setRenewalOk] = useState(true);
  const pendingSwitch = useRef<{ tenantId: string; remote: boolean } | null>(null);

  const grant = useSyncExternalStore(
    useCallback((cb: () => void) => tokens.subscribe(cb), [tokens]),
    () => tokens.get(),
  );

  // ---------------------------------------------------------------- bootstrap
  useEffect(() => {
    let active = true;
    void (async () => {
      const started = await runtime.start();
      if (!active) return;
      if (started.capability === "unsupported") return setPhase("unsupported");
      if (started.guard === "blocked") return setPhase("blocked");
      try {
        await coordinator.bootstrap();
        if (active) setPhase("ready");
      } catch (error) {
        if (!active) return;
        setBootError(error);
        setPhase("unavailable");
      }
    })();
    const unsubscribeGuard = runtime.guard?.subscribe((state) => {
      if (state === "blocked") {
        tokens.clear(); // this tab stops using the session; the active tab owns it now
        setPhase("blocked");
      }
    });
    return () => {
      active = false;
      unsubscribeGuard?.();
    };
  }, [attempt, coordinator, runtime, tokens]);

  // ---------------------------------------------------------------- coordinator events
  useEffect(
    () =>
      coordinator.subscribe((event) => {
        if (event.type === "ended") {
          setLastEnd({ reason: event.reason, remote: event.remote });
          if (event.remote && event.reason === "logged-out") {
            toast({ title: "You signed out in another tab.", tone: "info" });
          }
        } else if (event.type === "session-replaced") {
          pendingSwitch.current = { tenantId: event.tenantId, remote: event.remote };
        } else if (event.type === "renewal") {
          setRenewalOk(event.ok);
        }
      }),
    [coordinator, toast],
  );

  useEffect(() => {
    if (grant) setLastEnd(null);
  }, [grant]);

  // Catch up after the tab was hidden (missed messages, expiry while asleep).
  useEffect(() => {
    const onVisibility = () => {
      if (document.visibilityState === "visible") coordinator.onVisible();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, [coordinator]);

  // ---------------------------------------------------------------- current user
  const sessionId = grant?.sessionId ?? "none";
  const meQuery = useQuery({
    queryKey: keys.me(sessionId),
    queryFn: ({ signal }) => api.get<MeResponse>("/v1/me", { signal }),
    enabled: grant !== null,
    staleTime: 60_000,
  });
  const me =
    grant && meQuery.data && meQuery.data.tenant.id === grant.tenantId ? meQuery.data : undefined;

  // After a workspace change (here or in another tab), move to the new workspace's URL before
  // paint, so the previous workspace's page is never shown under the new session.
  useLayoutEffect(() => {
    const pending = pendingSwitch.current;
    if (!pending || !me || me.tenant.id !== pending.tenantId) return;
    pendingSwitch.current = null;
    navigate(`/w/${me.tenant.slug}`, { replace: true });
    toast({
      title: pending.remote
        ? `Switched to ${me.tenant.name} in another tab.`
        : `Switched to ${me.tenant.name}.`,
      tone: "info",
    });
  }, [me, navigate, toast]);

  const can = useCallback(
    (permission: Permission) => hasPermission(me?.permissions, permission),
    [me],
  );

  const switchWorkspace = useCallback(
    async (tenantId: string) => {
      try {
        await coordinator.switchTenant(tenantId);
      } catch (error) {
        toast({
          title: "Couldn't switch workspace",
          description: errorMessage(error),
          tone: "error",
        });
      }
    },
    [coordinator, toast],
  );

  const logout = useCallback(async () => {
    const { serverConfirmed } = await coordinator.logout();
    if (!serverConfirmed) {
      toast({
        title: "Signed out in this browser.",
        description: "Orbyte couldn't be reached to end the session on the server.",
        tone: "error",
      });
    }
  }, [coordinator, toast]);

  const value = useMemo<SessionContextValue>(
    () => ({
      phase,
      bootError,
      retry: () => {
        setBootError(null);
        setPhase("starting");
        setAttempt((n) => n + 1);
      },
      takeOver: () => {
        runtime.guard?.takeOver();
        setPhase("starting");
        setAttempt((n) => n + 1);
      },
      grant,
      me,
      meError: meQuery.error,
      meLoading: grant !== null && !me && !meQuery.error,
      refetchMe: () => void meQuery.refetch(),
      lastEnd,
      renewalOk,
      can,
      switchWorkspace,
      logout,
    }),
    [
      phase,
      bootError,
      runtime,
      grant,
      me,
      meQuery,
      lastEnd,
      renewalOk,
      can,
      switchWorkspace,
      logout,
    ],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionContextValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession outside SessionProvider");
  return value;
}

/** For pages inside the authenticated shell, where `me` is guaranteed. */
export function useCurrentSession(): SessionContextValue & { me: MeResponse } {
  const session = useSession();
  if (!session.me) throw new Error("useCurrentSession outside an authenticated route");
  return session as SessionContextValue & { me: MeResponse };
}
