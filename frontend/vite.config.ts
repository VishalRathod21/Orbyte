import { fileURLToPath, URL } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

// The SPA must share an origin with the API (ADR-0036): no CORS, SameSite=Strict cookies.
// In development the Vite server proxies the API paths; in production the `web` service does.
const API_PATHS = ["/v1", "/healthz", "/readyz", "/.well-known"];

export default defineConfig(({ mode }) => {
  // Empty prefix: read NEXUS_* for this config only. Nothing here reaches the browser bundle,
  // which only ever sees import.meta.env.VITE_* (none are used).
  const env = loadEnv(mode, process.cwd(), "NEXUS_");
  const target = env.NEXUS_API_PROXY_TARGET ?? "http://127.0.0.1:8080";
  const proxy = Object.fromEntries(
    API_PATHS.map((path) => [path, { target, changeOrigin: false, xfwd: true }]),
  );
  return {
    plugins: [react()],
    resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
    server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
    preview: { host: "127.0.0.1", port: 4173, strictPort: true, proxy },
    build: {
      target: "es2022",
      sourcemap: false,
      // Never inline assets as data: URIs: the Content-Security-Policy allows fonts and
      // images from this origin only (deploy/web/templates/csp-app.inc).
      assetsInlineLimit: 0,
      cssCodeSplit: true,
      rollupOptions: {
        output: {
          // Merge very small shared chunks into a neighbour: fewer requests, same caching.
          experimentalMinChunkSize: 8_000,
          // Long-lived vendor chunks: app releases don't invalidate the framework in caches.
          manualChunks(id) {
            // Match the package directory directly under node_modules, nothing deeper: a
            // looser pattern put @floating-ui/react-dom into "react", which made the react and
            // ui chunks import each other and crashed the production build at startup (G2.19).
            const path = id.replaceAll("\\", "/");
            const at = path.lastIndexOf("/node_modules/");
            if (at < 0) return undefined;
            const name = /^((?:@[^/]+\/)?[^/]+)/.exec(path.slice(at + 14))?.[1] ?? "";
            if (["react", "react-dom", "scheduler", "react-router"].includes(name)) return "react";
            if (
              name.startsWith("@radix-ui/") ||
              name.startsWith("@floating-ui/") ||
              name === "cmdk"
            )
              return "ui";
            if (name === "zod" || name === "react-hook-form" || name.startsWith("@hookform/"))
              return "forms";
            return "vendor";
          },
        },
      },
    },
  };
});
