/**
 * Route guards (frontend-architecture.md, Routing strategy). They decide what to render; the
 * backend still authorizes every call.
 */
import { ArrowLeftRight } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Navigate, Outlet, useLocation, useParams, useSearchParams } from "react-router";
import { useSession, useCurrentSession } from "@/auth/SessionProvider";
import type { Permission } from "@/auth/permissions";
import { Button, buttonVariants } from "@/components/ui/button";
import { CenteredCard } from "@/components/CenteredCard";
import { ErrorState } from "@/components/ui/feedback";
import { safeNext } from "@/lib/safeRedirect";
import { Link } from "react-router";
import {
  BootErrorPage,
  ForbiddenPage,
  FullPageLoading,
  NotFoundPage,
  TabBlockedPage,
  UnsupportedBrowserPage,
} from "./errors/SystemPages";

/** Phases that block every route (before any session decision can be made). */
function PhaseGate({ children }: { children: ReactNode }) {
  const session = useSession();
  switch (session.phase) {
    case "starting":
      return <FullPageLoading />;
    case "unsupported":
      return <UnsupportedBrowserPage />;
    case "blocked":
      return <TabBlockedPage onTakeOver={session.takeOver} />;
    case "unavailable":
      return <BootErrorPage error={session.bootError} onRetry={session.retry} />;
    case "ready":
      return <>{children}</>;
  }
}

/** Authenticated area: a live session and a loaded /v1/me, or a redirect. */
export function RequireSession() {
  const session = useSession();
  const location = useLocation();
  if (session.phase !== "ready") return <PhaseGate>{null}</PhaseGate>;
  if (!session.grant) {
    const here = safeNext(location.pathname + location.search);
    const query = here ? `?next=${encodeURIComponent(here)}` : "";
    if (session.lastEnd?.reason === "expired")
      return <Navigate to={`/session-expired${query}`} replace />;
    if (session.lastEnd?.reason === "logged-out") return <Navigate to="/login" replace />;
    return <Navigate to={`/login${query}`} replace />;
  }
  if (session.meError && !session.me) {
    return (
      <CenteredCard title="Can't load your workspace">
        <ErrorState error={session.meError} onRetry={session.refetchMe} />
      </CenteredCard>
    );
  }
  if (!session.me) return <FullPageLoading />;
  return <Outlet />;
}

/** Login and signup: signed-in users go straight to their workspace (or a safe `next`). */
export function PublicOnly() {
  const session = useSession();
  const [params] = useSearchParams();
  if (session.phase !== "ready") return <PhaseGate>{null}</PhaseGate>;
  if (session.grant && session.me) {
    const next = safeNext(params.get("next"));
    return <Navigate to={next ?? `/w/${session.me.tenant.slug}`} replace />;
  }
  if (session.grant) return <FullPageLoading />;
  return <Outlet />;
}

/** Pages reachable in any state (forgot password, session expired, invitation, 403, 404). */
export function AnyPhase() {
  return (
    <PhaseGate>
      <Outlet />
    </PhaseGate>
  );
}

/**
 * `/`: signed-in visitors go to their workspace; everyone else sees the public page (G2.20).
 * The public page is also shown when the app itself can't run here (an unsupported browser, a
 * second tab in single-tab mode, the API unreachable): it needs no session and calls no API.
 */
export function HomeRoute({ children }: { children: ReactNode }) {
  const session = useSession();
  if (session.phase === "starting") return <FullPageLoading />;
  if (session.phase === "ready" && session.grant) {
    if (session.me) return <Navigate to={`/w/${session.me.tenant.slug}`} replace />;
    return <FullPageLoading />;
  }
  return <>{children}</>;
}

/**
 * `/w/:slug` must name the session's workspace. One browser holds one workspace at a time (the
 * refresh cookie is shared), so a different slug is never switched silently: members are offered
 * an explicit switch, everyone else gets 404 (as the backend would answer).
 */
export function WorkspaceGate({ children }: { children: ReactNode }) {
  const { me, switchWorkspace } = useCurrentSession();
  const { slug } = useParams();
  const [switching, setSwitching] = useState(false);
  if (slug === me.tenant.slug) return <>{children}</>;
  const target = me.tenants.find((t) => t.slug === slug);
  if (!target) return <NotFoundPage homeHref={`/w/${me.tenant.slug}`} />;
  return (
    <CenteredCard
      icon={<ArrowLeftRight />}
      title={`Switch to ${target.name}?`}
      description={
        <>
          You&apos;re signed in to <span className="font-medium text-fg">{me.tenant.name}</span>.
          Switching changes the workspace in every Orbyte tab in this browser.
        </>
      }
    >
      <div className="flex flex-col gap-2">
        <Button
          variant="primary"
          size="lg"
          loading={switching}
          onClick={async () => {
            setSwitching(true);
            await switchWorkspace(target.id);
            setSwitching(false);
          }}
        >
          Switch to {target.name}
        </Button>
        <Link
          to={`/w/${me.tenant.slug}`}
          className={buttonVariants({ variant: "ghost", size: "lg" })}
        >
          Stay in {me.tenant.name}
        </Link>
      </div>
    </CenteredCard>
  );
}

/** Whole pages the role can never use render the 403 page (inside the shell). */
export function RequirePermission({
  permission,
  children,
}: {
  permission: Permission;
  children: ReactNode;
}) {
  const { can, me } = useCurrentSession();
  if (!can(permission))
    return <ForbiddenPage inShell role={me.role} homeHref={`/w/${me.tenant.slug}`} />;
  return <>{children}</>;
}
