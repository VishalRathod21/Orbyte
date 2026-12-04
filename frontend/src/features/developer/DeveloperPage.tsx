/**
 * Developer: how to call this workspace's API, which models and providers serve it, what it used,
 * and which tools agents can reach. Every block is gated on the permission its endpoint needs and
 * says so when the viewer lacks it. There is no logs or traces API in the backend, so there is no
 * such block: the audit log (Activity) and agent-run timelines are the event records that exist.
 */
import { Check, Copy, KeyRound, Plug, ServerCog, Wrench } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import type { ProviderOut } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import type { Permission } from "@/auth/permissions";
import { Badge, ErrorState, Skeleton, StatusDot } from "@/components/ui/feedback";
import { cn } from "@/lib/cn";
import { UsagePanel } from "@/features/activity/UsagePanel";
import { useModels } from "@/features/ask/AskProvider";
import { tierLabel } from "@/features/ask/presentation";
import { useProviders, useToolServers, useTools } from "@/features/agents/queries";

function Block({
  id,
  index,
  title,
  description,
  aside,
  children,
}: {
  id: string;
  index: string;
  title: string;
  description: ReactNode;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section
      aria-labelledby={id}
      className="grid gap-6 border-t border-border py-10 lg:grid-cols-[280px_minmax(0,1fr)] lg:gap-12"
    >
      <div>
        <p className="label text-accent">{index}</p>
        <h2 id={id} className="mt-2 text-h1 text-fg">
          {title}
        </h2>
        <p className="mt-2 text-body text-fg-muted">{description}</p>
        {aside ? <div className="mt-4">{aside}</div> : null}
      </div>
      <div className="min-w-0">{children}</div>
    </section>
  );
}

function Needs({ permission }: { permission: Permission }) {
  return (
    <p className="rounded-md border border-dashed border-border px-4 py-6 text-center text-body text-fg-muted">
      Your role doesn&apos;t include{" "}
      <span className="font-mono text-mono text-fg">{permission}</span>.
    </p>
  );
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        });
      }}
      className="inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-small text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg"
    >
      {copied ? (
        <Check className="size-3.5" aria-hidden="true" />
      ) : (
        <Copy className="size-3.5" aria-hidden="true" />
      )}
      {copied ? "Copied" : label}
    </button>
  );
}

export function quickstartCurl(origin: string): string {
  return [
    `curl -s ${origin}/v1/rag/query \\`,
    `  -H "X-API-Key: $NEXUS_API_KEY" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -d '{"question": "What is our data retention period?", "mode": "answer"}'`,
  ].join("\n");
}

function QuickStart() {
  const { me, can } = useCurrentSession();
  const origin = window.location.origin;
  const curl = quickstartCurl(origin);
  return (
    <Block
      id="dev-quickstart"
      index="01"
      title="Call the API"
      description="Server-to-server calls use an API key in the X-API-Key header. Keys are scoped to a role in this workspace and shown once when created."
      aside={
        can("apikeys:manage") ? (
          <Link
            to={`/w/${me.tenant.slug}/settings/api-keys`}
            className="inline-flex items-center gap-2 text-body text-accent hover:text-accent-hover"
          >
            <KeyRound className="size-4" aria-hidden="true" />
            Manage API keys
          </Link>
        ) : null
      }
    >
      <div className="nx-card overflow-hidden rounded-lg border border-border">
        <div className="flex items-center justify-between border-b border-border px-4 py-2">
          <span className="label">POST /v1/rag/query</span>
          <CopyButton text={curl} label="Copy" />
        </div>
        {/* Scrolls sideways on narrow screens, so it must be reachable by keyboard (Milestone 6). */}
        <pre
          // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scrollable region must be focusable (WCAG 2.1.1)
          tabIndex={0}
          role="region"
          aria-label="Example request"
          className="overflow-x-auto px-4 py-4 font-mono text-mono leading-6 text-fg"
        >
          {curl}
        </pre>
      </div>
      <dl className="mt-5 grid gap-4 text-small sm:grid-cols-3">
        <div>
          <dt className="label">Base URL</dt>
          <dd className="mt-1 break-all font-mono text-mono text-fg">{origin}</dd>
        </div>
        <div>
          <dt className="label">Workspace</dt>
          <dd className="mt-1 font-mono text-mono text-fg">{me.tenant.slug}</dd>
        </div>
        <div>
          <dt className="label">Answers</dt>
          <dd className="mt-1 text-fg">
            answered · insufficient_evidence · no_evidence · not_generated
          </dd>
        </div>
      </dl>
    </Block>
  );
}

function Models() {
  const { allowed, query } = useModels();
  return (
    <Block
      id="dev-models"
      index="02"
      title="Models"
      description="Answer routes this workspace can use. Routes are configured by your Orbyte operator; the default isn't exposed."
    >
      {!allowed ? (
        <Needs permission="gateway:use" />
      ) : query.isPending ? (
        <Skeleton className="h-28" />
      ) : query.isError ? (
        <ErrorState
          title="Couldn't load models"
          error={query.error}
          onRetry={() => void query.refetch()}
        />
      ) : query.data.items.length === 0 ? (
        <p className="text-body text-fg-muted">No model routes are configured.</p>
      ) : (
        <ul className="grid gap-3 sm:grid-cols-2">
          {query.data.items.map((m) => (
            <li
              key={m.model}
              className="nx-card flex items-start justify-between gap-3 rounded-lg border border-border px-4 py-3"
            >
              <div className="min-w-0">
                <p className="truncate font-mono text-[14px] text-fg">{m.model}</p>
                <p className="mt-1 text-small text-fg-muted">
                  {tierLabel(m)} · {m.external ? "external provider" : "runs locally"}
                </p>
              </div>
              <Badge tone={m.available ? "success" : "neutral"}>
                {m.available ? "available" : "not enabled"}
              </Badge>
            </li>
          ))}
        </ul>
      )}
    </Block>
  );
}

const CIRCUIT = {
  closed: { tone: "success", label: "Healthy" },
  half_open: { tone: "warning", label: "Recovering" },
  open: { tone: "danger", label: "Paused after failures" },
} as const;

function ProviderRow({ p }: { p: ProviderOut }) {
  const circuit = CIRCUIT[p.circuit] ?? { tone: "neutral", label: p.circuit };
  return (
    <tr className="border-b border-border last:border-b-0">
      <td className="h-12 pr-4">
        <span className="font-mono text-mono text-fg">{p.provider}</span>
        <span className="ml-2 text-caption text-fg-subtle">
          {p.external ? "external" : "local"}
        </span>
      </td>
      <td className="pr-4">
        {p.configured ? (
          <StatusDot tone={circuit.tone} label={circuit.label} />
        ) : (
          <StatusDot tone="neutral" label="Not configured" />
        )}
      </td>
      <td className="pr-4 text-small text-fg-muted">
        {p.reachable === null ? "Not checked" : p.reachable ? "Reachable" : "Unreachable"}
        {p.consecutive_failures > 0 ? ` · ${p.consecutive_failures} failures` : ""}
        {p.retry_after_seconds > 0 ? ` · retry in ${p.retry_after_seconds} s` : ""}
      </td>
      <td className="font-mono text-caption text-fg-muted">{p.routes.join(", ") || "—"}</td>
    </tr>
  );
}

function Providers() {
  const { can } = useCurrentSession();
  const allowed = can("observability:read");
  const providers = useProviders(allowed);
  return (
    <Block
      id="dev-providers"
      index="03"
      title="Provider health"
      description="Circuit state of each inference provider, as the gateway sees it. Refreshed every 30 s."
    >
      {!allowed ? (
        <Needs permission="observability:read" />
      ) : providers.isPending ? (
        <Skeleton className="h-28" />
      ) : providers.isError ? (
        <ErrorState
          title="Couldn't load provider health"
          error={providers.error}
          onRetry={() => void providers.refetch()}
        />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-body">
            <caption className="sr-only">Inference providers</caption>
            <thead>
              <tr className="border-b border-border text-left">
                <th scope="col" className="label h-9 pr-4 font-normal">
                  Provider
                </th>
                <th scope="col" className="label h-9 pr-4 font-normal">
                  Circuit
                </th>
                <th scope="col" className="label h-9 pr-4 font-normal">
                  Reachability
                </th>
                <th scope="col" className="label h-9 font-normal">
                  Routes
                </th>
              </tr>
            </thead>
            <tbody>
              {providers.data.items.map((p) => (
                <ProviderRow key={p.provider} p={p} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Block>
  );
}

function Usage() {
  const { me, can } = useCurrentSession();
  return (
    <Block
      id="dev-usage"
      index="04"
      title="Usage"
      description="Model calls in the last 30 days, by people, API keys and background tasks such as agent runs."
    >
      {can("billing:read") ? (
        <UsagePanel tenantId={me.tenant.id} />
      ) : (
        <Needs permission="billing:read" />
      )}
    </Block>
  );
}

function Tools() {
  const { can } = useCurrentSession();
  const allowed = can("agents:read");
  const tools = useTools(allowed);
  const servers = useToolServers(allowed);
  return (
    <Block
      id="dev-tools"
      index="05"
      title="Tools and MCP servers"
      description="Tools registered for agents in this workspace and the tool servers your operator configured."
    >
      {!allowed ? (
        <Needs permission="agents:read" />
      ) : (
        <div className="flex flex-col gap-6">
          <div>
            <p className="label mb-2">Servers</p>
            {servers.isPending ? (
              <Skeleton className="h-12" />
            ) : servers.isError ? (
              <ErrorState
                title="Couldn't load tool servers"
                error={servers.error}
                onRetry={() => void servers.refetch()}
              />
            ) : servers.data.items.length === 0 ? (
              <p className="text-body text-fg-muted">No tool servers are configured.</p>
            ) : (
              <ul className="flex flex-wrap gap-2">
                {servers.data.items.map((s) => (
                  <li
                    key={s.alias}
                    className="nx-card inline-flex items-center gap-2 rounded-md border border-border px-3 py-2"
                  >
                    <ServerCog className="size-4 text-fg-subtle" aria-hidden="true" />
                    <span className="font-mono text-mono text-fg">{s.alias}</span>
                    <span className="text-caption text-fg-subtle">{s.host}</span>
                    <StatusDot
                      tone={s.available ? "success" : "danger"}
                      label={s.available ? "up" : "down"}
                    />
                    {s.external ? <Badge tone="warning">external</Badge> : null}
                  </li>
                ))}
              </ul>
            )}
          </div>
          <div>
            <p className="label mb-2">Registered tools</p>
            {tools.isPending ? (
              <Skeleton className="h-24" />
            ) : tools.isError ? (
              <ErrorState
                title="Couldn't load tools"
                error={tools.error}
                onRetry={() => void tools.refetch()}
              />
            ) : tools.data.items.length === 0 ? (
              <p className="text-body text-fg-muted">
                No tools registered. Agents answer from documents only.
              </p>
            ) : (
              <ul className="divide-y divide-border border-y border-border">
                {tools.data.items.map((t) => (
                  <li
                    key={t.id}
                    className="grid gap-1 py-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center sm:gap-4"
                  >
                    <div className="min-w-0">
                      <p className="flex items-center gap-2">
                        <Wrench className="size-3.5 text-fg-subtle" aria-hidden="true" />
                        <span className="truncate font-mono text-mono text-fg">{t.ref}</span>
                      </p>
                      <p className="mt-0.5 line-clamp-1 text-small text-fg-muted">
                        {t.description || "No description."}
                      </p>
                      {t.unusable_reason ? (
                        <p className="mt-0.5 text-small text-danger">
                          Unusable: {t.unusable_reason}
                        </p>
                      ) : null}
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      <Badge tone={t.enabled ? "success" : "neutral"}>
                        {t.enabled ? "enabled" : "disabled"}
                      </Badge>
                      <Badge tone={t.read_only ? "info" : "warning"}>
                        {t.read_only ? "read-only" : "can change data"}
                      </Badge>
                      {t.requires_approval ? <Badge tone="warning">needs approval</Badge> : null}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </Block>
  );
}

export function DeveloperPage() {
  const { me, can } = useCurrentSession();
  return (
    <div className={cn("flex flex-col")}>
      <div className="flex max-w-[72ch] items-start gap-3 pb-8">
        <Plug className="mt-1 size-5 shrink-0 text-accent" aria-hidden="true" />
        <p className="text-body text-fg-muted">
          Everything an integrator needs from this workspace: how to authenticate, what answers your
          calls, what it has used and which tools agents can reach. Request logs and traces
          aren&apos;t available in Orbyte yet; the{" "}
          {can("audit:read") ? (
            <Link
              to={`/w/${me.tenant.slug}/activity`}
              className="text-fg underline-offset-4 hover:underline"
            >
              Activity
            </Link>
          ) : (
            <span className="text-fg">Activity</span>
          )}{" "}
          log and agent-run timelines are the records that exist.
        </p>
      </div>
      <QuickStart />
      <Models />
      <Providers />
      <Usage />
      <Tools />
    </div>
  );
}
