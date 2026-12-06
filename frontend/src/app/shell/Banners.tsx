/**
 * Global banners above the header: offline, session renewal trouble, and degraded services
 * (GET /readyz at most once per 60 s; dismissible for this page session only). In the public
 * demo, one more: what the demo is, so nobody mistakes it for a private workspace.
 */
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, Info, WifiOff, X } from "lucide-react";
import { useState, useSyncExternalStore, type ReactNode } from "react";
import { keys } from "@/api/keys";
import { useApi } from "@/auth/RuntimeContext";
import { useSession } from "@/auth/SessionProvider";
import { isPublicDemo } from "@/lib/publicDemo";

function subscribeOnline(onChange: () => void) {
  window.addEventListener("online", onChange);
  window.addEventListener("offline", onChange);
  return () => {
    window.removeEventListener("online", onChange);
    window.removeEventListener("offline", onChange);
  };
}

function Banner({
  icon,
  children,
  onDismiss,
}: {
  icon: ReactNode;
  children: ReactNode;
  onDismiss?: () => void;
}) {
  return (
    <div
      role="status"
      className="flex items-center gap-2 border-b border-warning/30 bg-warning/12 px-4 py-2 text-small text-fg"
    >
      <span className="text-warning [&_svg]:size-4">{icon}</span>
      <span className="flex-1">{children}</span>
      {onDismiss ? (
        <button
          type="button"
          onClick={onDismiss}
          aria-label="Dismiss"
          className="rounded p-1 text-fg-muted hover:text-fg"
        >
          <X className="size-4" aria-hidden="true" />
        </button>
      ) : null}
    </div>
  );
}

export function Banners() {
  const api = useApi();
  const { renewalOk } = useSession();
  const online = useSyncExternalStore(subscribeOnline, () => navigator.onLine);
  const [degradedDismissed, setDegradedDismissed] = useState(false);
  const [demoDismissed, setDemoDismissed] = useState(false);
  const readiness = useQuery({
    queryKey: keys.readiness(),
    queryFn: ({ signal }) => api.get<{ status: string }>("/readyz", { signal }),
    refetchInterval: 60_000,
    staleTime: 60_000,
    retry: false,
  });
  const degraded = readiness.isError && readiness.error && online;
  return (
    <>
      {isPublicDemo() && !demoDismissed ? (
        <Banner icon={<Info />} onDismiss={() => setDemoDismissed(true)}>
          Public read-only demo: public sample documents only. It is retrieval-only: a question
          returns the relevant passages with their citations, and no answer is generated, because no
          inference model is configured. Uploads, agents and approvals are switched off. Don&apos;t
          enter personal or confidential information.
        </Banner>
      ) : null}
      {!online ? (
        <Banner icon={<WifiOff />}>
          You&apos;re offline. Orbyte will reconnect when your connection returns.
        </Banner>
      ) : null}
      {online && !renewalOk ? (
        <Banner icon={<AlertTriangle />}>
          Can&apos;t reach Orbyte to renew your session. Retrying…
        </Banner>
      ) : null}
      {degraded && !degradedDismissed ? (
        <Banner icon={<AlertTriangle />} onDismiss={() => setDegradedDismissed(true)}>
          Some Orbyte services are unavailable. Answers or processing may fail.
        </Banner>
      ) : null}
    </>
  );
}
