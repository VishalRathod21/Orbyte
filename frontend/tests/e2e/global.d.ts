// Development-only hooks installed by src/app/devHooks.ts (Vite dev server only).
export {};

declare global {
  interface Window {
    __nexusDev?: {
      refreshCount: () => number;
      refresh: () => Promise<string>;
      breakAccessToken: () => boolean;
      burst: (n: number) => Promise<string[]>;
      queryKeys: () => unknown[];
      epoch: () => number;
      tenantId: () => string | null;
      crossTab: () => boolean;
    };
  }
}
