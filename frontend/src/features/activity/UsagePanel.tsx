/**
 * Model usage for the last 30 days, `GET /v1/llm/usage` (`billing:read`, owners and admins).
 *
 * Totals and a per-model breakdown from the API's own rows (people, API keys and background
 * tasks such as agent runs and evaluations). Cost is shown only as far as it is known: attempts
 * without a price are counted next to it, never folded into a total that looks complete.
 */
import { useQuery } from "@tanstack/react-query";
import { keys } from "@/api/keys";
import type { UsageSummary } from "@/api/types";
import { useApi } from "@/auth/RuntimeContext";
import { ErrorState, Skeleton } from "@/components/ui/feedback";

export const USAGE_DAYS = 30;

type Row = UsageSummary["items"][number];

export interface UsageTotals {
  attempts: number;
  succeeded: number;
  failed: number;
  inputTokens: number;
  outputTokens: number;
  costNanoUsd: number;
  withoutCost: number;
  byModel: { model: string; attempts: number; tokens: number; byTasks: number }[];
}

/** Sums the API rows (pure: unit-tested). */
export function usageTotals(rows: readonly Row[]): UsageTotals {
  const models = new Map<string, { attempts: number; tokens: number; byTasks: number }>();
  const totals: UsageTotals = {
    attempts: 0,
    succeeded: 0,
    failed: 0,
    inputTokens: 0,
    outputTokens: 0,
    costNanoUsd: 0,
    withoutCost: 0,
    byModel: [],
  };
  for (const row of rows) {
    totals.attempts += row.attempts;
    totals.succeeded += row.succeeded;
    totals.failed += row.failed;
    totals.inputTokens += row.input_tokens;
    totals.outputTokens += row.output_tokens;
    totals.costNanoUsd += row.cost_nanousd;
    totals.withoutCost += row.succeeded_without_cost;
    const entry = models.get(row.model) ?? { attempts: 0, tokens: 0, byTasks: 0 };
    entry.attempts += row.attempts;
    entry.tokens += row.input_tokens + row.output_tokens;
    if (row.actor_type === "task") entry.byTasks += row.attempts;
    models.set(row.model, entry);
  }
  totals.byModel = [...models.entries()]
    .map(([model, v]) => ({ model, ...v }))
    .sort((a, b) => b.attempts - a.attempts || a.model.localeCompare(b.model));
  return totals;
}

/** "$0.0123" from nano-dollars; "$0.00" when nothing is known. */
export function formatCost(nanoUsd: number): string {
  const usd = nanoUsd / 1e9;
  return `$${usd < 1 ? usd.toFixed(4) : usd.toFixed(2)}`;
}

const number = new Intl.NumberFormat();

export function UsagePanel({ tenantId }: { tenantId: string }) {
  const api = useApi();
  const usage = useQuery({
    queryKey: keys.usage(tenantId, USAGE_DAYS),
    queryFn: () => api.get<UsageSummary>("/v1/llm/usage", { query: { days: USAGE_DAYS } }),
  });

  if (usage.isPending) {
    return <Skeleton className="h-20 w-full" />;
  }
  if (usage.isError) {
    return (
      <ErrorState
        title="Usage could not be loaded"
        error={usage.error}
        onRetry={() => void usage.refetch()}
      />
    );
  }
  const totals = usageTotals(usage.data.items);
  return (
    <section
      aria-labelledby="usage-heading"
      className="flex flex-col gap-3 border-y border-border py-4"
    >
      <h2 id="usage-heading" className="text-body font-medium text-fg">
        Model usage, last {USAGE_DAYS} days
      </h2>
      {totals.attempts === 0 ? (
        <p className="text-small text-fg-muted">No model calls in this period.</p>
      ) : (
        <>
          <dl
            className="grid grid-cols-2 gap-x-6 gap-y-2 text-small sm:grid-cols-4"
            data-testid="usage-totals"
          >
            <div>
              <dt className="text-fg-muted">Model calls</dt>
              <dd className="tabular text-fg">
                {number.format(totals.attempts)}
                {totals.failed > 0 ? (
                  <span className="text-fg-muted"> · {number.format(totals.failed)} failed</span>
                ) : null}
              </dd>
            </div>
            <div>
              <dt className="text-fg-muted">Input tokens</dt>
              <dd className="tabular text-fg">{number.format(totals.inputTokens)}</dd>
            </div>
            <div>
              <dt className="text-fg-muted">Output tokens</dt>
              <dd className="tabular text-fg">{number.format(totals.outputTokens)}</dd>
            </div>
            <div>
              <dt className="text-fg-muted">Known cost</dt>
              <dd className="tabular text-fg">
                {formatCost(totals.costNanoUsd)}
                {totals.withoutCost > 0 ? (
                  <span className="text-fg-muted">
                    {" "}
                    · {number.format(totals.withoutCost)} calls without a price
                  </span>
                ) : null}
              </dd>
            </div>
          </dl>
          <table className="w-full text-small" aria-label="Usage by model">
            <thead>
              <tr className="text-left text-fg-muted">
                <th className="py-1 font-normal">Model</th>
                <th className="py-1 text-right font-normal">Calls</th>
                <th className="py-1 text-right font-normal">Tokens</th>
                <th className="py-1 text-right font-normal">By background tasks</th>
              </tr>
            </thead>
            <tbody>
              {totals.byModel.map((row) => (
                <tr key={row.model} className="border-t border-border">
                  <td className="py-1 font-mono text-mono text-fg">{row.model}</td>
                  <td className="tabular py-1 text-right text-fg">{number.format(row.attempts)}</td>
                  <td className="tabular py-1 text-right text-fg">{number.format(row.tokens)}</td>
                  <td className="tabular py-1 text-right text-fg-muted">
                    {number.format(row.byTasks)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
