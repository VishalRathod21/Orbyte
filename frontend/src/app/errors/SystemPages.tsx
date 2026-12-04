/**
 * System pages (screen-specifications.md A5, wireframes.md §7). Centered card: icon, title, one
 * sentence, one action.
 */
import { Ban, Compass, Hourglass, Layers, MonitorX, RefreshCw, ServerCrash } from "lucide-react";
import { Link, useRouteError, useSearchParams } from "react-router";
import { buttonVariants, Button } from "@/components/ui/button";
import { CenteredCard } from "@/components/CenteredCard";
import { ErrorState, LoadingRegion } from "@/components/ui/feedback";
import { safeNext } from "@/lib/safeRedirect";
import { cn } from "@/lib/cn";

export function NotFoundPage({
  homeHref = "/",
  inShell = false,
}: {
  homeHref?: string;
  inShell?: boolean;
}) {
  return (
    <CenteredCard
      inShell={inShell}
      icon={<Compass />}
      title="Not found"
      description="This page doesn't exist, or you don't have access to it."
    >
      <Link to={homeHref} className={buttonVariants({ variant: "primary", size: "lg" })}>
        Back to Overview
      </Link>
    </CenteredCard>
  );
}

export function ForbiddenPage({
  role,
  homeHref = "/",
  inShell = false,
}: {
  role?: string | undefined;
  homeHref?: string;
  inShell?: boolean;
}) {
  return (
    <CenteredCard
      inShell={inShell}
      icon={<Ban />}
      title="No access"
      description={
        <>
          You don&apos;t have access to this page.
          {role ? (
            <>
              {" "}
              Your role: <span className="font-medium text-fg">{role}</span>.
            </>
          ) : null}
        </>
      }
    >
      <Link to={homeHref} className={buttonVariants({ variant: "primary", size: "lg" })}>
        Back to Overview
      </Link>
    </CenteredCard>
  );
}

export function SessionExpiredPage() {
  const [params] = useSearchParams();
  const next = safeNext(params.get("next"));
  const href = next ? `/login?next=${encodeURIComponent(next)}` : "/login";
  return (
    <CenteredCard
      icon={<Hourglass />}
      title="Your session ended"
      description="Sign in again to continue."
    >
      <Link to={href} className={cn(buttonVariants({ variant: "primary", size: "lg" }), "w-full")}>
        Sign in again
      </Link>
    </CenteredCard>
  );
}

export function UnsupportedBrowserPage() {
  return (
    <CenteredCard
      icon={<MonitorX />}
      title="This browser isn't supported"
      description="Orbyte needs a current version of Chrome, Edge, Firefox or Safari to keep your session safe across tabs. Open Orbyte over HTTPS (or on localhost) in a current browser."
    />
  );
}

export function TabBlockedPage({ onTakeOver }: { onTakeOver: () => void }) {
  return (
    <CenteredCard
      icon={<Layers />}
      title="Orbyte is open in another tab"
      description="This browser can't coordinate a session between tabs, so Orbyte runs in one tab at a time. Use the other tab, or continue here and that tab will pause."
    >
      <Button variant="primary" size="lg" className="w-full" onClick={onTakeOver}>
        Use Orbyte in this tab
      </Button>
    </CenteredCard>
  );
}

export function BootErrorPage({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <CenteredCard icon={<ServerCrash />} title="Can't start Orbyte">
      <ErrorState title="Couldn't restore your session" error={error} onRetry={onRetry} />
    </CenteredCard>
  );
}

export function FullPageLoading({ label = "Loading Orbyte" }: { label?: string }) {
  return (
    <div className="flex min-h-full items-center justify-center">
      <LoadingRegion label={label}>
        <div className="mx-auto size-6 animate-spin rounded-full border-2 border-border-strong border-t-accent" />
      </LoadingRegion>
    </div>
  );
}

/**
 * A lazily loaded page whose code failed to download. Browsers word it differently: Chromium
 * "Failed to fetch dynamically imported module", Firefox "error loading dynamically imported
 * module", Safari "Importing a module script failed".
 */
export function isChunkLoadError(error: unknown): boolean {
  return (
    error instanceof Error &&
    /dynamically imported module|importing a module script failed|unable to preload css/i.test(
      error.message,
    )
  );
}

/** Route errorElement: render failures and loader errors. Never shows stack traces. */
export function RouteErrorBoundary() {
  const error = useRouteError();
  if (isChunkLoadError(error)) {
    return (
      <CenteredCard
        icon={<RefreshCw />}
        title="Reload to continue"
        description="Part of Orbyte couldn't be loaded. You may be offline, or a newer version may have been released since you opened this tab."
      >
        <Button variant="primary" size="lg" onClick={() => window.location.reload()}>
          Reload
        </Button>
      </CenteredCard>
    );
  }
  return (
    <CenteredCard icon={<ServerCrash />} title="Something went wrong">
      <ErrorState
        title="This page failed to load"
        error={error}
        onRetry={() => window.location.reload()}
      />
    </CenteredCard>
  );
}
