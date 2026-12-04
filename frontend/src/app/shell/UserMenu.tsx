import { ChevronsUpDown, Keyboard, LogOut, Monitor, Moon, Sun, UserRound } from "lucide-react";
import { useNavigate } from "react-router";
import { useCurrentSession } from "@/auth/SessionProvider";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuShortcut,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/cn";
import { useTheme, type ThemePreference } from "@/lib/theme";
import { useShell } from "./ShellContext";

export function initials(name: string, email: string): string {
  const source = name.trim() || email;
  const parts = source.split(/[\s@._-]+/).filter(Boolean);
  return ((parts[0]?.[0] ?? "?") + (parts[1]?.[0] ?? "")).toUpperCase();
}

export function UserMenu({ collapsed }: { collapsed: boolean }) {
  const { me, logout } = useCurrentSession();
  const { preference, setPreference } = useTheme();
  const { openShortcuts } = useShell();
  const navigate = useNavigate();
  const displayName = me.user.full_name || me.user.email;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={`Account menu for ${displayName}`}
        className={cn(
          "flex w-full items-center gap-2.5 rounded-md text-left transition-colors hover:bg-surface-hover",
          collapsed ? "size-10 justify-center" : "-mx-2 h-10 w-[calc(100%+1rem)] px-2",
        )}
      >
        <span
          aria-hidden="true"
          className="flex size-7 shrink-0 items-center justify-center rounded-full border border-border font-mono text-[10px] font-medium text-fg-muted"
        >
          {initials(me.user.full_name, me.user.email)}
        </span>
        {collapsed ? null : (
          <>
            <span className="min-w-0 flex-1 truncate text-body text-fg">{displayName}</span>
            <ChevronsUpDown className="size-4 shrink-0 text-fg-muted" aria-hidden="true" />
          </>
        )}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" side="top" className="w-[260px]">
        <div className="px-2 py-2">
          <p className="truncate text-body font-medium text-fg">{displayName}</p>
          <p className="truncate text-small text-fg-muted">{me.user.email}</p>
          <p className="mt-1 text-caption text-fg-subtle">
            Role in {me.tenant.name}: <span className="text-fg-muted">{me.role}</span>
          </p>
        </div>
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => navigate(`/w/${me.tenant.slug}/settings/profile`)}>
          <UserRound aria-hidden="true" />
          Profile &amp; password
        </DropdownMenuItem>
        <DropdownMenuItem onSelect={openShortcuts}>
          <Keyboard aria-hidden="true" />
          Keyboard shortcuts
          <DropdownMenuShortcut>?</DropdownMenuShortcut>
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuLabel>Theme</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={preference}
          onValueChange={(v) => setPreference(v as ThemePreference)}
        >
          <DropdownMenuRadioItem value="dark">
            <Moon aria-hidden="true" />
            Dark
          </DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="light">
            <Sun aria-hidden="true" />
            Light
          </DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="system">
            <Monitor aria-hidden="true" />
            System
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuItem destructive onSelect={() => void logout()}>
          <LogOut aria-hidden="true" />
          Log out
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
