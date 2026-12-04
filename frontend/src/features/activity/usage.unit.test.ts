import { describe, expect, it } from "vitest";
import { formatCost, usageTotals } from "./UsagePanel";

const row = (over: Record<string, unknown>) => ({
  day: "2026-11-28",
  model: "local",
  actor_type: "user" as const,
  attempts: 1,
  succeeded: 1,
  failed: 0,
  fallback_attempts: 0,
  input_tokens: 10,
  output_tokens: 5,
  succeeded_without_usage: 0,
  cost_nanousd: 0,
  succeeded_without_cost: 1,
  ...over,
});

describe("usage totals", () => {
  it("sums rows and groups by model, counting background tasks apart", () => {
    const totals = usageTotals([
      row({ attempts: 3, succeeded: 2, failed: 1, input_tokens: 30, output_tokens: 6 }),
      row({ actor_type: "task", attempts: 2, succeeded: 2, input_tokens: 20, output_tokens: 4 }),
      row({ model: "fast", cost_nanousd: 2_500_000, succeeded_without_cost: 0 }),
    ]);
    expect(totals.attempts).toBe(6);
    expect(totals.failed).toBe(1);
    expect(totals.inputTokens).toBe(60);
    expect(totals.costNanoUsd).toBe(2_500_000);
    expect(totals.withoutCost).toBe(2);
    expect(totals.byModel).toEqual([
      { model: "local", attempts: 5, tokens: 60, byTasks: 2 },
      { model: "fast", attempts: 1, tokens: 15, byTasks: 0 },
    ]);
  });

  it("is empty without rows", () => {
    expect(usageTotals([]).attempts).toBe(0);
  });

  it("formats nano-dollars", () => {
    expect(formatCost(2_500_000)).toBe("$0.0025");
    expect(formatCost(12_340_000_000)).toBe("$12.34");
  });
});
