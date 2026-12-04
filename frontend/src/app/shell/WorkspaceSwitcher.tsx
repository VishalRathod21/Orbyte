/**
 * Workspace switcher (information-architecture.md). Lists GET /v1/me `tenants[]`; switching calls
 * POST /v1/auth/switch-tenant through the coordinator (new session, old one revoked, every tab
 * follows). There is no "create workspace" while signed in: the API has none.
 */
import { Check, ChevronsUpDown, Link2 } from "lucide-react";
import { useNavigate } from "react-router";
import { useCurrentSession } from "@/auth/SessionProvider";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/cn";

function initial(name: string): string {
  return name.trim().charAt(0).toUpperCase() || "?";
}

export function WorkspaceSwitcher({ collapsed }: { collapsed: boolean }) {
  const { me, switchWorkspace } = useCurrentSession();
  const navigate = useNavigate();
  const current = me.tenant;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={`Workspace: ${current.name}. Switch workspace`}
        className={cn(
          "flex w-full items-center gap-2.5 rounded-md text-left transition-colors hover:bg-surface-hover",
          collapsed ? "size-10 justify-center p-0" : "-mx-2 h-12 w-[calc(100%+1rem)] px-2",
        )}
      >
        <span
          aria-hidden="true"
          className="flex size-7 shrink-0 items-center justify-center rounded border border-border-strong/50 font-mono text-caption text-fg"
        >
          {initial(current.name)}
        </span>
        {collapsed ? null : (
          <>
            <span className="flex min-w-0 flex-1 flex-col">
              <span className="truncate text-body font-semibold tracking-[-0.01em] text-fg">
                {current.name}
              </span>
              <span className="truncate font-mono text-caption text-fg-subtle">{current.slug}</span>
            </span>
            <ChevronsUpDown className="size-4 shrink-0 text-fg-muted" aria-hidden="true" />
          </>
        )}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-[260px]">
        <DropdownMenuLabel>Workspaces</DropdownMenuLabel>
        {me.tenants.map((tenant) => {
          const isCurrent = tenant.id === current.id;
          return (
            <DropdownMenuItem
              key={tenant.id}
              className="h-auto py-1.5"
              aria-current={isCurrent ? "true" : undefined}
              onSelect={() => {
                if (!isCurrent) void switchWorkspace(tenant.id);
              }}
            >
              <span
                aria-hidden="true"
                className="flex size-6 shrink-0 items-center justify-center rounded bg-surface-hover text-caption text-fg"
              >
                {initial(tenant.name)}
              </span>
              <span className="flex min-w-0 flex-1 flex-col">
                <span className="truncate">{tenant.name}</span>
                <span className="truncate text-caption text-fg-subtle">
                  {tenant.slug} · {tenant.role}
                </span>
              </span>
              {isCurrent ? <Check className="text-accent" aria-label="Current workspace" /> : null}
            </DropdownMenuItem>
          );
        })}
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => navigate("/invite")}>
          <Link2 aria-hidden="true" />
          Join with an invitation link…
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
