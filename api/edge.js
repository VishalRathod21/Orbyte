// Orbyte cloud demo: Vercel Serverless Function adapter for the read-only edge proxy.
//
// Shares all security policies, CSP headers, read-only allow-lists, SSE streaming and visitor
// session flow with deploy/cloud-demo/pages/_worker.js. On Vercel, static assets in frontend/dist
// are served directly by the CDN; everything else is rewritten to /api/edge?__orbyte_edge_path=/$1.
import { readFile } from "node:fs/promises";
import { createWorker } from "../deploy/cloud-demo/pages/_worker.js";

const DEFAULT_SHELL_URL = new URL("./_shell.html", import.meta.url);
const VERCEL_FORWARD_HEADERS = [
  "x-vercel-forwarded-for",
  "x-real-ip",
  "x-forwarded-for",
  "user-agent",
  "x-request-id",
];

function vercelClientAddress(request) {
  const raw =
    request.headers.get("x-vercel-forwarded-for") ||
    request.headers.get("x-real-ip") ||
    request.headers.get("x-forwarded-for") ||
    "";
  const first = raw.split(",")[0].trim();
  return /^[0-9a-fA-F:.]{3,45}$/.test(first) ? first : "0.0.0.0";
}

function resolveVercelUrl(request) {
  const url = new URL(request.url);
  if (url.pathname === "/api/edge") {
    const rawPaths = url.searchParams.getAll("__orbyte_edge_path");
    if (rawPaths.length === 0) return null;
    const raw = rawPaths[rawPaths.length - 1];
    url.searchParams.delete("__orbyte_edge_path");
    url.pathname = "/" + raw.replace(/^\/+/, "");
  }
  return url;
}

export function createVercelEdge(options = {}) {
  let cachedShell = null;
  const shellUrl = options.shellUrl ?? DEFAULT_SHELL_URL;

  const worker = createWorker({
    clientAddress: options.clientAddress ?? vercelClientAddress,
    forwardHeaders: options.forwardHeaders ?? VERCEL_FORWARD_HEADERS,
    resolveUrl: options.resolveUrl ?? resolveVercelUrl,
    // Static files in outputDirectory are served directly by Vercel's CDN before rewrites;
    // any named file reaching the function does not exist.
    loadAsset: options.loadAsset ?? (async () => null),
    loadShell:
      options.loadShell ??
      (async (env) => {
        if (typeof env?.ORBYTE_SHELL_HTML === "string") return env.ORBYTE_SHELL_HTML;
        if (cachedShell === null) {
          cachedShell = await readFile(shellUrl, "utf8").catch(() => null);
        }
        return cachedShell;
      }),
  });

  return {
    fetch(request, env) {
      return worker.fetch(request, env ?? process.env);
    },
  };
}

export default createVercelEdge();

