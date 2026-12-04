/**
 * The conversation strip above the Ask page's questions (Phase 3, ADR-0042): which saved
 * conversation the next answer goes to, the user's recent conversations to reopen, and starting
 * a new one. Conversations are private to the signed-in user (the server enforces it).
 */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, History, Plus } from "lucide-react";
import { useSyncExternalStore } from "react";
import { keys } from "@/api/keys";
import type { ConversationPage } from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useToast } from "@/components/ui/toast";
import { errorMessage } from "@/api/errors";
import type { AskSession } from "./askSession";

const RECENT = 20;

function when(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function ConversationBar({
  session,
  busy,
  onChanged,
}: {
  session: AskSession;
  busy: boolean;
  onChanged: () => void;
}) {
  const api = useApi();
  const { me, can } = useCurrentSession();
  const toast = useToast();
  const client = useQueryClient();
  const current = useSyncExternalStore(session.subscribeConversation, session.getConversation);
  const allowed = can("chat:use");
  const recent = useQuery({
    queryKey: keys.conversations(me.tenant.id),
    queryFn: ({ signal }) =>
      api.get<ConversationPage>("/v1/conversations", { query: { limit: RECENT }, signal }),
    enabled: allowed,
    staleTime: 15_000,
  });
  if (!allowed) return null;

  const open = async (id: string) => {
    try {
      if (await session.open(id)) onChanged();
    } catch (error) {
      toast({
        title: "Couldn't open the conversation",
        description: errorMessage(error),
        tone: "error",
      });
      void client.invalidateQueries({ queryKey: keys.conversations(me.tenant.id) });
    }
  };

  return (
    <div className="mb-6 flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
      <p className="min-w-0 truncate text-small text-fg-muted">
        {current ? (
          <>
            <span className="label mr-2">Conversation</span>
            <span className="text-fg">{current.title}</span>
          </>
        ) : (
          <span>New conversation · saved when you ask, visible only to you</span>
        )}
      </p>
      <div className="flex items-center gap-2">
        <DropdownMenu onOpenChange={(open) => open && void recent.refetch()}>
          <DropdownMenuTrigger asChild>
            <Button variant="secondary" disabled={busy} aria-label="Open a saved conversation">
              <History aria-hidden="true" />
              History
              <ChevronDown aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-[340px]">
            <DropdownMenuLabel>Your conversations</DropdownMenuLabel>
            {recent.isPending ? (
              <p className="px-2 py-1.5 text-small text-fg-muted">Loading…</p>
            ) : recent.isError ? (
              <p className="px-2 py-1.5 text-small text-fg-muted">
                Couldn&apos;t load your conversations.
              </p>
            ) : recent.data.items.length === 0 ? (
              <p className="px-2 py-1.5 text-small text-fg-muted">No saved conversations yet.</p>
            ) : (
              recent.data.items.map((item) => (
                <DropdownMenuItem
                  key={item.id}
                  onSelect={() => void open(item.id)}
                  className="h-auto flex-col items-start py-1.5"
                >
                  <span className="max-w-full truncate">{item.title}</span>
                  <span className="text-caption font-normal text-fg-muted">
                    {when(item.updated_at)}
                  </span>
                </DropdownMenuItem>
              ))
            )}
            <DropdownMenuSeparator />
            <p className="px-2 py-1 text-caption text-fg-subtle">
              Saved answers keep links to their sources, not the passage text.
            </p>
          </DropdownMenuContent>
        </DropdownMenu>
        <Button
          variant="secondary"
          disabled={busy}
          onClick={() => {
            if (session.startNew()) onChanged();
          }}
        >
          <Plus aria-hidden="true" />
          New conversation
        </Button>
      </div>
    </div>
  );
}
