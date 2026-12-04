/**
 * Where the browser tests run (G2.19). One suite, two targets:
 *
 * - Default: the Vite dev server on http://127.0.0.1:5173 (plain HTTP, unprefixed cookies).
 * - NEXUS_E2E_BASE_URL=https://host[:port]: the production `web` server (nginx, TLS, Secure
 *   cookies with the __Secure-/__Host- prefixes, the Content-Security-Policy).
 *
 * NEXUS_E2E_TLS_INSECURE=1 accepts a certificate from a private CA (local production-like runs).
 * NEXUS_E2E_DEV_HOOKS=0|1 says whether the build under test carries window.__nexusDev (the
 * production build never does; the `e2e` build mode does). NEXUS_E2E_REAL_MODEL=1 says the
 * answer model is a real one, not the deterministic fake.
 */
import { request, type APIRequestContext } from "@playwright/test";

export const BASE = (process.env.NEXUS_E2E_BASE_URL ?? "http://127.0.0.1:5173").replace(/\/$/, "");
export const EXTERNAL = process.env.NEXUS_E2E_BASE_URL !== undefined;
export const SECURE = BASE.startsWith("https://");
export const TLS_INSECURE = process.env.NEXUS_E2E_TLS_INSECURE === "1";
export const DEV_HOOKS =
  process.env.NEXUS_E2E_DEV_HOOKS !== undefined
    ? process.env.NEXUS_E2E_DEV_HOOKS === "1"
    : !EXTERNAL;
export const REAL_MODEL = process.env.NEXUS_E2E_REAL_MODEL === "1";

/** Cookie names follow the backend's NEXUS_AUTH_COOKIE_SECURE (always true behind TLS). */
export const COOKIES = SECURE
  ? { refresh: "__Secure-nexus_refresh", csrf: "__Host-nexus_csrf" }
  : { refresh: "nexus_refresh", csrf: "nexus_csrf" };

/** A fresh API client on the same origin as the app (no browser, no cookies shared). */
export function apiContext(): Promise<APIRequestContext> {
  return request.newContext({ baseURL: BASE, ignoreHTTPSErrors: TLS_INSECURE });
}

export function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
