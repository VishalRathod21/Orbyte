/**
 * The workspace's agents (GET /v1/agents) and "Start run" (POST /v1/agents/{id}/runs, which also
 * needs `documents:read` and `chat:use`). Creating and editing agents is not offered here yet:
 * the API exists (`agents:manage`) but the form needs its own review.
 */
import { Bot, Play } from "lucide-react";
import { useId, useRef, useState } from "react";
import { useNavigate } from "react-router";
import type { AgentOut } from "@/api/types";
import { errorMessage } from "@/api/errors";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Badge, EmptyState, ErrorState, LoadingRegion, Skeleton } from "@/components/ui/feedback";
import { relativeTime } from "@/lib/format";
import { newIdempotencyKey, useAgents, useStartRun } from "./queries";

const TEMPLATE_TEXT: Record<string, string> = {
  rag_qa: "Answers one question from the workspace's documents.",
  tool_loop: "Plans, searches and calls registered tools, then answers with citations.",
};

const MAX_INPUT = 2000;

function StartRunDialog({ agent, onClose }: { agent: AgentOut; onClose: () => void }) {
  const { me } = useCurrentSession();
  const start = useStartRun(agent.id);
  const navigate = useNavigate();
  const [input, setInput] = useState("");
  const [key] = useState(newIdempotencyKey);
  const submitting = useRef(false); // one request per submission (the key also protects the server)
  const inputId = useId();
  const trimmed = input.trim();

  return (
    <Dialog open onOpenChange={(open) => (!open && !start.isPending ? onClose() : undefined)}>
      <DialogContent>
        <DialogHeader>
          <p className="label">Start a run</p>
          <DialogTitle>{agent.name}</DialogTitle>
          <DialogDescription>
            {TEMPLATE_TEXT[agent.template] ?? agent.description}
          </DialogDescription>
        </DialogHeader>
        <form
          id="start-run"
          onSubmit={(e) => {
            e.preventDefault();
            if (!trimmed || submitting.current) return;
            submitting.current = true;
            start.mutate(
              { input: trimmed, idempotencyKey: key },
              {
                onSuccess: (run) => navigate(`/w/${me.tenant.slug}/agents/runs/${run.id}`),
                onSettled: () => {
                  submitting.current = false;
                },
              },
            );
          }}
          className="flex flex-col gap-2"
        >
          <label htmlFor={inputId} className="text-body font-medium text-fg">
            What should the agent do?
          </label>
          <textarea
            id={inputId}
            value={input}
            maxLength={MAX_INPUT}
            rows={5}
            onChange={(e) => setInput(e.target.value)}
            className="w-full resize-y rounded-md border border-border-strong/60 bg-surface px-3 py-2 text-body text-fg placeholder:text-fg-subtle focus:border-accent focus:outline-none"
            placeholder="Summarise the open vendor risks in our security reviews."
          />
          <p className="tabular self-end text-caption text-fg-subtle">
            {input.length} / {MAX_INPUT}
          </p>
          {start.isError ? (
            <p role="alert" className="text-small text-danger">
              {errorMessage(start.error)}
            </p>
          ) : null}
        </form>
        <DialogFooter>
          <Button variant="secondary" onClick={onClose} disabled={start.isPending}>
            Cancel
          </Button>
          <Button
            variant="primary"
            type="submit"
            form="start-run"
            loading={start.isPending}
            disabled={!trimmed}
          >
            <Play aria-hidden="true" />
            Start run
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function DefinitionsTab() {
  const { can } = useCurrentSession();
  const agents = useAgents();
  const [starting, setStarting] = useState<AgentOut | null>(null);
  const canRun = can("agents:run") && can("documents:read") && can("chat:use");

  if (agents.isPending) {
    return (
      <LoadingRegion label="Loading agents">
        <div className="grid gap-4 md:grid-cols-2">
          <Skeleton className="h-40" />
          <Skeleton className="h-40" />
        </div>
      </LoadingRegion>
    );
  }
  if (agents.isError) {
    return (
      <ErrorState
        title="Couldn't load agents"
        error={agents.error}
        onRetry={() => void agents.refetch()}
      />
    );
  }
  const items = agents.data.items;
  if (items.length === 0) {
    return (
      <EmptyState
        icon={<Bot />}
        title="No agents in this workspace"
        body={`An owner or admin creates agents through the API. Templates available here: ${
          agents.data.templates.join(", ") || "none"
        }.`}
      />
    );
  }
  return (
    <section aria-label="Agents" className="grid gap-4 md:grid-cols-2">
      {items.map((agent) => {
        const config = agent.config as Record<string, unknown>;
        const tools = Array.isArray(config.tools) ? config.tools.length : null;
        const model = typeof config.model === "string" ? config.model : null;
        return (
          <article
            key={agent.id}
            aria-label={agent.name}
            className="nx-card flex flex-col rounded-lg border border-border p-5"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <p className="label">{agent.template.replace("_", " ")}</p>
                <h3 className="mt-1 truncate text-h2 text-fg">{agent.name}</h3>
              </div>
              <Badge tone={agent.enabled ? "success" : "neutral"}>
                {agent.enabled ? "enabled" : "disabled"}
              </Badge>
            </div>
            <p className="mt-2 line-clamp-2 text-body text-fg-muted">
              {agent.description || TEMPLATE_TEXT[agent.template] || "No description."}
            </p>
            <dl className="mt-4 flex flex-wrap gap-x-6 gap-y-2 text-small">
              <div>
                <dt className="label">Version</dt>
                <dd className="tabular mt-0.5 text-fg">v{agent.version}</dd>
              </div>
              {model ? (
                <div>
                  <dt className="label">Model</dt>
                  <dd className="mt-0.5 font-mono text-mono text-fg">{model}</dd>
                </div>
              ) : null}
              {tools !== null ? (
                <div>
                  <dt className="label">Tools</dt>
                  <dd className="tabular mt-0.5 text-fg">{tools}</dd>
                </div>
              ) : null}
              <div>
                <dt className="label">Updated</dt>
                <dd className="mt-0.5 text-fg">{relativeTime(agent.updated_at)}</dd>
              </div>
            </dl>
            {canRun ? (
              <div className="mt-5 flex justify-end border-t border-border pt-4">
                <Button
                  variant="primary"
                  disabled={!agent.enabled}
                  onClick={() => setStarting(agent)}
                >
                  <Play aria-hidden="true" />
                  Start run
                </Button>
              </div>
            ) : null}
          </article>
        );
      })}
      {starting ? <StartRunDialog agent={starting} onClose={() => setStarting(null)} /> : null}
    </section>
  );
}
