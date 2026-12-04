import { useCurrentSession } from "@/auth/SessionProvider";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { visibleNav } from "./nav";

function Keys({ keys }: { keys: string[] }) {
  return (
    <span className="flex gap-1">
      {keys.map((k) => (
        <kbd
          key={k}
          className="min-w-6 rounded border border-border-strong bg-surface px-1.5 text-center font-mono text-caption text-fg"
        >
          {k}
        </kbd>
      ))}
    </span>
  );
}

export function ShortcutsDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { can } = useCurrentSession();
  const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);
  const rows: Array<{ label: string; keys: string[] }> = [
    { label: "Open the command menu", keys: [isMac ? "⌘" : "Ctrl", "K"] },
    { label: "Go to Ask", keys: ["/"] },
    { label: "Show keyboard shortcuts", keys: ["?"] },
    ...visibleNav(can).map((item) => ({ label: `Go to ${item.label}`, keys: ["g", item.key] })),
  ];
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent width="form">
        <DialogHeader>
          <DialogTitle>Keyboard shortcuts</DialogTitle>
          <DialogDescription>Shortcuts are paused while you type in a field.</DialogDescription>
        </DialogHeader>
        <dl className="flex flex-col divide-y divide-border">
          {rows.map((row) => (
            <div key={row.label} className="flex items-center justify-between py-2">
              <dt className="text-body text-fg">{row.label}</dt>
              <dd>
                <Keys keys={row.keys} />
              </dd>
            </div>
          ))}
        </dl>
      </DialogContent>
    </Dialog>
  );
}
