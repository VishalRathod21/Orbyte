import { defineConfig, devices } from "@playwright/test";
import { BASE, EXTERNAL, TLS_INSECURE } from "./tests/e2e/target";

/**
 * End-to-end tests against the REAL backend through the Vite dev server's same-origin proxy.
 * Prerequisites (docs/frontend.md, "End-to-end tests"): an API on NEXUS_API_PROXY_TARGET
 * (default http://127.0.0.1:8080) with NEXUS_AUTH_COOKIE_SECURE=false,
 * NEXUS_AUTH_ALLOWED_ORIGINS=http://127.0.0.1:5173, NEXUS_SIGNUP_ENABLED=true and a short
 * NEXUS_ACCESS_TOKEN_TTL_SECONDS (60) so refresh cycles happen during the run.
 *
 * The same suite also runs against the production `web` server (nginx, TLS, Secure cookies):
 * set NEXUS_E2E_BASE_URL and see tests/e2e/target.ts and docs/frontend.md.
 *
 * Browser: the installed Microsoft Edge (channel "msedge"), so no browser download is needed.
 * Override with PLAYWRIGHT_CHANNEL=chrome.
 *
 * Other browsers (Milestone 6): NEXUS_E2E_BROWSERS is a comma-separated list of "edge",
 * "chromium" and "firefox". Each becomes a Playwright project, so `--project=firefox` selects
 * one. Chromium and Firefox are Playwright's own builds (`npx playwright install chromium
 * firefox`). Unset, the suite runs in Edge only, exactly as before.
 */
const VIEWPORT = { width: 1440, height: 900 };
const EDGE = {
  ...devices["Desktop Edge"],
  channel: process.env.PLAYWRIGHT_CHANNEL ?? "msedge",
  viewport: VIEWPORT,
};
const BROWSERS = {
  edge: EDGE,
  chromium: { ...devices["Desktop Chrome"], viewport: VIEWPORT },
  firefox: { ...devices["Desktop Firefox"], viewport: VIEWPORT },
} as const;
const requested = (process.env.NEXUS_E2E_BROWSERS ?? "")
  .split(",")
  .map((name) => name.trim())
  .filter(Boolean);
for (const name of requested) {
  if (!(name in BROWSERS)) throw new Error(`NEXUS_E2E_BROWSERS: unknown browser "${name}"`);
}

export default defineConfig({
  testDir: "tests/e2e",
  timeout: 180_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: BASE,
    ignoreHTTPSErrors: TLS_INSECURE,
    trace: "retain-on-failure",
    ...(requested.length === 0 ? EDGE : {}),
  },
  ...(requested.length === 0
    ? {}
    : {
        projects: requested.map((name) => ({
          name,
          use: BROWSERS[name as keyof typeof BROWSERS],
        })),
      }),
  // The production web server is started by Compose, not by Playwright.
  ...(EXTERNAL
    ? {}
    : {
        webServer: {
          command: "npm run dev",
          url: "http://127.0.0.1:5173/login",
          reuseExistingServer: true,
          timeout: 60_000,
        },
      }),
});
