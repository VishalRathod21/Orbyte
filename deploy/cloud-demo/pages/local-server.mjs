// Runs the cloud demo's worker on this machine, for rehearsals and tests:
//
//   node deploy/cloud-demo/pages/local-server.mjs --dist frontend/dist --port 8790
//
// with the worker's settings in the environment (ORBYTE_API_ORIGIN, ORBYTE_EDGE_KEY, ...; see
// deploy/cloud-demo/README.md). It listens on 127.0.0.1 only.
//
// It stands in for Cloudflare Pages in the ways the worker depends on:
//   * env.ASSETS serves the build directory like Pages does: "/" is index.html, "/index.html"
//     redirects to "/", and an unknown path gets index.html with status 200 (no 404.html);
//   * CF-Connecting-IP is set from the socket, and a value sent by the client is dropped.
// It is not Cloudflare: limits, caching, TLS and _headers/_routes.json are not reproduced.
import { createServer } from "node:http";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize, resolve, sep } from "node:path";
import { Readable } from "node:stream";

const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".webm": "video/webm",
  ".woff2": "font/woff2",
  ".txt": "text/plain; charset=utf-8",
  ".ico": "image/x-icon",
};

export function assetsFrom(directory) {
  const root = resolve(directory);
  const file = async (relative) => {
    const full = normalize(join(root, relative));
    if (full !== root && !full.startsWith(root + sep)) return null;
    const info = await stat(full).catch(() => null);
    if (!info || !info.isFile()) return null;
    return { body: await readFile(full), type: TYPES[extname(full).toLowerCase()] };
  };
  return {
    async fetch(request) {
      const path = decodeURIComponent(new URL(request.url).pathname);
      if (path === "/index.html") {
        return new Response(null, { status: 308, headers: { Location: "/" } });
      }
      const found = (await file(path === "/" ? "index.html" : path)) ?? (await file("index.html"));
      if (!found) return new Response("Not found", { status: 404 });
      return new Response(request.method === "HEAD" ? null : found.body, {
        status: 200,
        headers: {
          "Content-Type": found.type ?? "application/octet-stream",
          "Access-Control-Allow-Origin": "*", // Pages adds this to assets; the worker removes it
        },
      });
    },
  };
}

// An HTTP server on 127.0.0.1 that passes every request to worker.fetch(request, env).
export function serve(worker, env, port, { publicOrigin } = {}) {
  const server = createServer(async (incoming, outgoing) => {
    try {
      const headers = new Headers();
      for (let i = 0; i < incoming.rawHeaders.length; i += 2) {
        const name = incoming.rawHeaders[i];
        if (/^(cf-|x-forwarded-|x-real-ip$|forwarded$|host$|connection$)/i.test(name)) continue;
        headers.append(name, incoming.rawHeaders[i + 1]);
      }
      headers.set("CF-Connecting-IP", (incoming.socket.remoteAddress ?? "").replace(/^::ffff:/, ""));
      const origin = publicOrigin ?? `http://${incoming.headers.host}`;
      const hasBody = incoming.method !== "GET" && incoming.method !== "HEAD";
      const request = new Request(new URL(incoming.url, origin), {
        method: incoming.method,
        headers,
        body: hasBody ? Readable.toWeb(incoming) : undefined,
        duplex: hasBody ? "half" : undefined,
      });
      const response = await worker.fetch(request, env);
      const out = {};
      for (const [name, value] of response.headers) {
        if (name.toLowerCase() !== "set-cookie") out[name] = value;
      }
      const cookies = response.headers.getSetCookie();
      if (cookies.length) out["set-cookie"] = cookies;
      // The worker may answer without reading the request body (a refusal). Close the
      // connection then, so the unread bytes are not parsed as the next request.
      if (!incoming.readableEnded) out.connection = "close";
      outgoing.writeHead(response.status, out);
      if (response.body) {
        for await (const chunk of response.body) outgoing.write(chunk);
      }
      outgoing.end();
    } catch (error) {
      if (!outgoing.headersSent) outgoing.writeHead(500);
      outgoing.end();
      console.error("local-server:", error);
    }
  });
  return new Promise((ready) => server.listen(port, "127.0.0.1", () => ready(server)));
}

if (process.argv[1] && import.meta.url.endsWith(process.argv[1].replace(/\\/g, "/").split("/").pop())) {
  const args = process.argv.slice(2);
  const option = (name, fallback) => {
    const at = args.indexOf(`--${name}`);
    return at >= 0 ? args[at + 1] : fallback;
  };
  const dist = option("dist", "frontend/dist");
  const port = Number(option("port", "8790"));
  const { default: worker } = await import("./_worker.js");
  const env = { ...process.env, ASSETS: assetsFrom(dist) };
  await serve(worker, env, port, { publicOrigin: option("public-origin", undefined) });
  console.log(`cloud-demo worker on http://127.0.0.1:${port} (assets: ${resolve(dist)})`);
}
