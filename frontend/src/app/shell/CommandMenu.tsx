/**
 * Command menu, Cmd/Ctrl+K (information-architecture.md). Navigation and actions only: there is no
 * server-side document search (BD-9), and no documents are loaded in G2.15.
 */
import { Command } from "cmdk";
import {
  ArrowLeftRight,
  Keyboard,
  LogOut,
  Monitor,
  Moon,
  Search,
  Sun,
  Upload,
  MessageSquareText,
  ShieldAlert,
  Settings2,
} from "lucide-react";
import { useState, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { useUploads } from "@/features/knowledge/UploadProvider";
import { useTheme } from "@/lib/theme";
import { visibleNav, visibleSettings, workspacePath } from "./nav";

function Item({
  onSelect,
  icon,
  children,
  hint,
}: {
  onSelect: () => void;
  icon: ReactNode;
  children: ReactNode;
  hint?: string;
}) {
  return (
    <Command.Item
      onSelect={onSelect}
      className="flex h-10 cursor-default select-none items-center gap-3 rounded px-3 text-body text-fg-muted data-[selected=true]:bg-surface-hover data-[selected=true]:text-fg data-[selected=true]:shadow-[inset_2px_0_0_rgb(var(--accent))] [&_svg]:size-4 [&_svg]:text-fg-subtle"
    >
      {icon}
      <span className="flex-1">{children}</span>
      {hint ? <kbd className="label">{hint}</kbd> : null}
    </Command.Item>
  );
}

/**
 * Run the selected command once the list reflects the current search text. Two animation frames
 * are enough for the library to filter and select; a few more are allowed before giving up.
 */
function runSelectedWhenSettled(root: HTMLElement, attempt = 0): void {
  requestAnimationFrame(() => {
    const item = root.querySelector<HTMLElement>('[cmdk-item][aria-selected="true"]');
    if (attempt >= 1 && item) item.click();
    else if (attempt < 8) runSelectedWhenSettled(root, attempt + 1);
  });
}

const groupClass =
  "border-t border-border px-1.5 pb-1.5 first:border-t-0 [&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:pb-1.5 [&_[cmdk-group-heading]]:pt-3 [&_[cmdk-group-heading]]:font-mono [&_[cmdk-group-heading]]:text-[11px] [&_[cmdk-group-heading]]:font-medium [&_[cmdk-group-heading]]:uppercase [&_[cmdk-group-heading]]:tracking-[0.08em] [&_[cmdk-group-heading]]:text-fg-subtle";

export function CommandMenu({
  open,
  onOpenChange,
  onShowShortcuts,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onShowShortcuts: () => void;
}) {
  const { me, can, switchWorkspace, logout } = useCurrentSession();
  const { setPreference } = useTheme();
  const uploads = useUploads();
  const navigate = useNavigate();
  const [page, setPage] = useState<"root" | "workspaces">("root");
  const [search, setSearch] = useState("");
  const slug = me.tenant.slug;

  const run = (action: () => void) => {
    onOpenChange(false);
    setPage("root");
    setSearch("");
    action();
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) {
          setPage("root");
          setSearch("");
        }
      }}
    >
      <DialogContent
        width="command"
        hideClose
        className="top-[14%] translate-y-0 overflow-hidden p-0 sm:p-0"
      >
        <DialogTitle className="sr-only">Command menu</DialogTitle>
        <DialogDescription className="sr-only">
          Go to a page or run an action. Use the arrow keys to choose.
        </DialogDescription>
        <Command
          label="Command menu"
          loop
          onKeyDown={(event) => {
            if (event.key === "Backspace" && !search && page !== "root") {
              event.preventDefault();
              setPage("root");
            }
            if (event.key === "Enter" && !event.nativeEvent.isComposing) {
              // The menu library applies newly typed text one scheduler tick after the input
              // event, so its own Enter handling drops an Enter that arrives in that gap (fast
              // typing, or a busy page). Handle Enter here instead: wait for the list to settle,
              // then run whatever is selected.
              event.preventDefault();
              runSelectedWhenSettled(event.currentTarget);
            }
          }}
        >
          <div className="flex items-center gap-3 border-b border-border px-5">
            <Search className="size-4 text-fg-muted" aria-hidden="true" />
            <Command.Input
              value={search}
              onValueChange={setSearch}
              placeholder={
                page === "workspaces" ? "Switch to workspace…" : "Type a command or search pages…"
              }
              className="h-14 flex-1 bg-transparent text-[16px] text-fg outline-none placeholder:text-fg-subtle"
            />
          </div>
          <Command.List className="max-h-[min(380px,52dvh)] overflow-y-auto">
            <Command.Empty className="px-3 py-6 text-center text-body text-fg-muted">
              No results.
            </Command.Empty>
            {page === "root" ? (
              <>
                <Command.Group heading="Go to" className={groupClass}>
                  {visibleNav(can).map((item) => {
                    const Icon = item.icon;
                    return (
                      <Item
                        key={item.id}
                        icon={<Icon aria-hidden="true" />}
                        hint={`g ${item.key}`}
                        onSelect={() => run(() => navigate(workspacePath(slug, item.path)))}
                      >
                        {item.label}
                      </Item>
                    );
                  })}
                  {visibleSettings(can).map((section) => (
                    <Item
                      key={section.id}
                      icon={<Settings2 aria-hidden="true" />}
                      onSelect={() =>
                        run(() => navigate(workspacePath(slug, `settings/${section.id}`)))
                      }
                    >
                      Settings: {section.label}
                    </Item>
                  ))}
                </Command.Group>
                <Command.Group heading="Actions" className={groupClass}>
                  <Item
                    icon={<MessageSquareText aria-hidden="true" />}
                    hint="/"
                    onSelect={() => run(() => navigate(workspacePath(slug, "ask")))}
                  >
                    Ask a question
                  </Item>
                  {can("documents:write") ? (
                    <Item
                      icon={<Upload aria-hidden="true" />}
                      onSelect={() => run(() => uploads.openDialog())}
                    >
                      Upload documents
                    </Item>
                  ) : null}
                  {can("tenant:update") ? (
                    <Item
                      icon={<ShieldAlert aria-hidden="true" />}
                      onSelect={() => run(() => navigate(workspacePath(slug, "knowledge/review")))}
                    >
                      Review flagged documents
                    </Item>
                  ) : null}
                  {me.tenants.length > 1 ? (
                    <Item
                      icon={<ArrowLeftRight aria-hidden="true" />}
                      onSelect={() => {
                        setPage("workspaces");
                        setSearch("");
                      }}
                    >
                      Switch workspace…
                    </Item>
                  ) : null}
                  <Item
                    icon={<Keyboard aria-hidden="true" />}
                    hint="?"
                    onSelect={() => run(onShowShortcuts)}
                  >
                    Keyboard shortcuts
                  </Item>
                  <Item
                    icon={<Moon aria-hidden="true" />}
                    onSelect={() => run(() => setPreference("dark"))}
                  >
                    Theme: Dark
                  </Item>
                  <Item
                    icon={<Sun aria-hidden="true" />}
                    onSelect={() => run(() => setPreference("light"))}
                  >
                    Theme: Light
                  </Item>
                  <Item
                    icon={<Monitor aria-hidden="true" />}
                    onSelect={() => run(() => setPreference("system"))}
                  >
                    Theme: System
                  </Item>
                  <Item
                    icon={<LogOut aria-hidden="true" />}
                    onSelect={() => run(() => void logout())}
                  >
                    Log out
                  </Item>
                </Command.Group>
              </>
            ) : (
              <Command.Group heading="Workspaces" className={groupClass}>
                {me.tenants
                  .filter((t) => t.id !== me.tenant.id)
                  .map((tenant) => (
                    <Item
                      key={tenant.id}
                      icon={<ArrowLeftRight aria-hidden="true" />}
                      onSelect={() => run(() => void switchWorkspace(tenant.id))}
                    >
                      {tenant.name} <span className="text-fg-subtle">· {tenant.slug}</span>
                    </Item>
                  ))}
              </Command.Group>
            )}
          </Command.List>
          <div
            aria-hidden="true"
            className="flex items-center gap-5 border-t border-border px-5 py-2.5"
          >
            <span className="label">↑↓ Move</span>
            <span className="label">↵ Run</span>
            <span className="label ml-auto">Esc Close</span>
          </div>
        </Command>
      </DialogContent>
    </Dialog>
  );
}
