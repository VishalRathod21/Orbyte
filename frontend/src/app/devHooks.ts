/**
 * Development-only diagnostics for the Playwright suite. Installed only when
 * `import.meta.env.DEV` is true (the Vite dev server); the production build strips this module
 * (verified by the build check: no "__nexusDev" in dist/).
 *
 * Deliberately exposes no token values: only counters, the cache's query keys, and controls that
 * exercise the real coordinator paths.
 */
import type { SessionRuntime } from "@/auth/runtime";

export interface NexusDevHooks {
  refreshCount: () => number;
  refresh: () => Promise<string>;
  /** Invalidate this tab's access token signature so the next API calls get 401. */
  breakAccessToken: () => boolean;
  /** Fire N concurrent authenticated requests (GET /v1/me); resolves with their outcomes. */
  burst: (n: number) => Promise<string[]>;
  queryKeys: () => unknown[];
  epoch: () => number;
  tenantId: () => string | null;
  crossTab: () => boolean;
}

declare global {
  interface Window {
    __nexusDev?: NexusDevHooks;
  }
}

export function installDevHooks(runtime: SessionRuntime): void {
  const { coordinator, tokens, api, queryClient } = runtime;
  window.__nexusDev = {
    refreshCount: () => coordinator.refreshCount,
    refresh: () =>
      coordinator.refresh().then(
        () => "ok",
        (e: unknown) => String((e as { kind?: string }).kind ?? e),
      ),
    breakAccessToken: () => {
      const grant = tokens.get();
      if (!grant) return false;
      const [header, payload] = grant.accessToken.split(".");
      tokens.set({ ...grant, accessToken: `${header}.${payload}.invalid-signature` });
      return true;
    },
    burst: (n) =>
      Promise.all(
        Array.from({ length: n }, () =>
          api.get("/v1/me").then(
            () => "ok",
            (e: unknown) => String((e as { kind?: string }).kind ?? e),
          ),
        ),
      ),
    queryKeys: () =>
      queryClient
        .getQueryCache()
        .getAll()
        .map((q) => q.queryKey),
    epoch: () => tokens.epoch,
    tenantId: () => tokens.get()?.tenantId ?? null,
    crossTab: () => coordinator.crossTab,
  };
}
