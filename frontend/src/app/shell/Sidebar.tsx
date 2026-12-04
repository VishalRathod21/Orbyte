import { PanelLeftClose, PanelLeftOpen } from "lucide-react";
import { NavLink } from "react-router";
import { preloadPage } from "../pages";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Logo } from "@/components/Logo";
import { useModels } from "@/features/ask/AskProvider";
import { usePendingApprovalCount } from "@/features/agents/pending";
import { Tooltip } from "@/components/ui/tooltip";
import { cn } from "@/lib/cn";
import { NAV_CHUNK, visibleNav, workspacePath, type NavItem } from "./nav";
import { UserMenu } from "./UserMenu";
import { WorkspaceSwitcher } from "./WorkspaceSwitcher";

/**
 * "Local inference" appears when every available model is local (information-architecture.md).
 * Needs gateway:use for GET /v1/llm/models; hidden otherwise.
 */
function LocalInference({ collapsed }: { collapsed: boolean }) {
  const { allowed, query: models } = useModels();
  const available = models.data?.items.filter((m) => m.available) ?? [];
  if (!allowed || available.length === 0 || available.some((m) => m.external)) return null;
  const content = (
    <span className="label inline-flex items-center gap-2">
      <span aria-hidden="true" className="size-1.5 rounded-full bg-success" />
      <span className={cn(collapsed && "sr-only")}>Local inference</span>
    </span>
  );
  return collapsed ? (
    <Tooltip content="Local inference: every available model runs locally">{content}</Tooltip>
  ) : (
    content
  );
}

function NavEntry({
  item,
  slug,
  collapsed,
  onNavigate,
  badge = 0,
}: {
  item: NavItem;
  slug: string;
  collapsed: boolean;
  onNavigate?: (() => void) | undefined;
  /** A count that needs attention (pending approvals on Agents). */
  badge?: number;
}) {
  const Icon = item.icon;
  const link = (
    <NavLink
      to={workspacePath(slug, item.path)}
      end={item.path === ""}
      onClick={onNavigate}
      onPointerEnter={() => preloadPage(NAV_CHUNK[item.id])}
      onFocus={() => preloadPage(NAV_CHUNK[item.id])}
      aria-label={collapsed ? item.label : undefined}
      className={({ isActive }) =>
        cn(
          "group relative flex h-8 items-center gap-3 rounded-md text-body transition-colors",
          collapsed ? "w-10 justify-center" : "-mx-2 px-2",
          isActive ? "font-medium text-fg" : "text-fg-muted hover:bg-surface-hover hover:text-fg",
        )
      }
    >
      {({ isActive }) => (
        <>
          {isActive ? (
            <span
              aria-hidden="true"
              className={cn(
                "absolute top-1.5 h-5 w-[2px] bg-accent",
                collapsed ? "-left-3" : "-left-3",
              )}
            />
          ) : null}
          <Icon className="size-4 shrink-0" aria-hidden="true" />
          {collapsed && badge > 0 ? (
            <span
              aria-hidden="true"
              className="absolute right-1.5 top-1.5 size-1.5 rounded-full bg-warning"
            />
          ) : null}
          {collapsed ? null : (
            <>
              <span className="flex-1 truncate">{item.label}</span>
              {badge > 0 ? (
                <span
                  className="tabular rounded-full bg-warning/12 px-1.5 text-caption text-warning group-hover:hidden"
                  aria-label={`${badge} waiting for approval`}
                >
                  {badge}
                </span>
              ) : null}
              <kbd className="font-mono text-caption font-normal text-fg-subtle opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">
                g {item.key}
              </kbd>
            </>
          )}
        </>
      )}
    </NavLink>
  );
  return collapsed ? (
    <Tooltip
      content={
        <span>
          {item.label} <kbd className="ml-1 font-mono text-fg-subtle">g {item.key}</kbd>
        </span>
      }
    >
      {link}
    </Tooltip>
  ) : (
    link
  );
}

export function SidebarContent({
  collapsed,
  onNavigate,
  onToggleCollapse,
}: {
  collapsed: boolean;
  onNavigate?: () => void;
  onToggleCollapse?: (() => void) | undefined;
}) {
  const { me, can } = useCurrentSession();
  const items = visibleNav(can);
  const primary = items.filter((i) => !i.secondary);
  const secondary = items.filter((i) => i.secondary);
  const pendingApprovals = usePendingApprovalCount();
  return (
    <div
      className={cn("flex h-full flex-col gap-5 py-4", collapsed ? "items-center px-3" : "px-5")}
    >
      <div
        className={cn(
          "flex h-8 items-center",
          collapsed ? "justify-center" : "justify-between px-1",
        )}
      >
        <Logo compact={collapsed} />
        {onToggleCollapse && !collapsed ? (
          <Tooltip content="Collapse sidebar" side="bottom">
            <button
              type="button"
              onClick={onToggleCollapse}
              aria-label="Collapse sidebar"
              className="rounded-md p-1 text-fg-muted hover:bg-surface-hover hover:text-fg"
            >
              <PanelLeftClose className="size-4" aria-hidden="true" />
            </button>
          </Tooltip>
        ) : null}
      </div>
      <WorkspaceSwitcher collapsed={collapsed} />
      <nav aria-label="Main" className="flex w-full flex-1 flex-col gap-0.5">
        <ul className="flex flex-col gap-0.5">
          {primary.map((item) => (
            <li key={item.id} className={cn(collapsed && "flex justify-center")}>
              <NavEntry
                item={item}
                slug={me.tenant.slug}
                collapsed={collapsed}
                onNavigate={onNavigate}
                badge={item.id === "agents" ? pendingApprovals : 0}
              />
            </li>
          ))}
        </ul>
        <div role="separator" className="my-3 h-px w-full bg-border" />
        <ul className="flex flex-col gap-0.5">
          {secondary.map((item) => (
            <li key={item.id} className={cn(collapsed && "flex justify-center")}>
              <NavEntry
                item={item}
                slug={me.tenant.slug}
                collapsed={collapsed}
                onNavigate={onNavigate}
              />
            </li>
          ))}
        </ul>
      </nav>
      {onToggleCollapse && collapsed ? (
        <Tooltip content="Expand sidebar">
          <button
            type="button"
            onClick={onToggleCollapse}
            aria-label="Expand sidebar"
            className="rounded-md p-2 text-fg-muted hover:bg-surface-hover hover:text-fg"
          >
            <PanelLeftOpen className="size-4" aria-hidden="true" />
          </button>
        </Tooltip>
      ) : null}
      <LocalInference collapsed={collapsed} />
      <div className="w-full border-t border-border pt-3">
        <UserMenu collapsed={collapsed} />
      </div>
    </div>
  );
}
