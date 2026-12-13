// Tests of the Vercel edge adapter (api/edge.js), vercel.json and deploy/cloud-demo/vercel/assemble.mjs.
//
//   node --test deploy/cloud-demo/vercel/
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, mkdir, readFile, rm, stat, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { after, before, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import { createVercelEdge } from "../../../api/edge.js";

const execFileAsync = promisify(execFile);
const here = dirname(fileURLToPath(import.meta.url));
const repo = resolve(here, "..", "..", "..");
const EDGE_KEY = `edge-${"v".repeat(40)}`;
const HOST_PASSWORD = "host-password-for-vercel-tests";
const CONVERSATION = "018f3f4e-0000-7000-8000-000000000001";

const api = { seen: [], mode: {}, server: null, origin: "" };

function apiHandler(req, res) {
  const chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", () => {
    const body = Buffer.concat(chunks).toString("utf8");
    api.seen.push({ method: req.method, url: req.url, headers: req.headers, body });
    const path = req.url.split("?")[0];
    const send = (status, value, headers = {}) => {
      res.writeHead(status, { "Content-Type": "application/json", ...headers });
      res.end(JSON.stringify(value));
    };
    if (path === "/readyz") return send(200, { status: "ready" });
    if (path === "/.well-known/jwks.json") return send(200, { keys: [] });
    if (path === "/v1/me") return send(200, { user: "x" });
    if (path === "/v1/auth/login") {
      if (JSON.parse(body).password !== HOST_PASSWORD) return send(401, { status: 401 });
      return send(200, { access_token: "host-token-1", expires_in: 900 });
    }
    if (path === "/v1/invitations" && req.method === "POST") {
      return send(201, { invitation: { id: "i" }, token: "invite-token" });
    }
    if (path === "/v1/invitations/accept") {
      const membership = { id: "t", slug: "samples", name: "Samples", role: "viewer" };
      return send(
        200,
        { access_token: "VISITOR-TOKEN", expires_in: 900, tenant: membership, tenants: [membership] },
        {
          "Set-Cookie": [
            "__Secure-nexus_refresh=r1; Path=/v1/auth; HttpOnly; Secure; SameSite=Strict",
            "__Host-nexus_csrf=c1; Path=/; Secure; SameSite=Strict",
          ],
        },
      );
    }
    if (path === `/v1/conversations/${CONVERSATION}/messages`) {
      res.writeHead(200, { "Content-Type": "text/event-stream", "X-Accel-Buffering": "no" });
      res.write("event: delta\ndata: streamed\n\n");
      return res.end("event: answer\ndata: done\n\n");
    }
    return send(200, { ok: true });
  });
}

let edge;
let shellPath;
let tempDir;

const baseEnv = () => ({
  ORBYTE_API_ORIGIN: api.origin,
  ORBYTE_EDGE_KEY: EDGE_KEY,
  ORBYTE_DEMO_TENANT_SLUG: "samples",
  ORBYTE_DEMO_HOST_EMAIL: "demo-host@example.com",
  ORBYTE_DEMO_HOST_PASSWORD: HOST_PASSWORD,
  ORBYTE_DEMO_GUEST_EMAIL_DOMAIN: "visitors.example.com",
});

async function callEdge(method, path, { headers = {}, body, envOverrides = {} } = {}) {
  const url = `https://orbyte-demo.vercel.app${path}`;
  const init = { method, headers };
  if (body !== undefined) init.body = body;
  const req = new Request(url, init);
  const res = await edge.fetch(req, { ...baseEnv(), ...envOverrides });
  return {
    status: res.status,
    headers: res.headers,
    setCookies: res.headers.getSetCookie(),
    text: await res.text(),
  };
}

before(async () => {
  tempDir = await mkdtemp(join(tmpdir(), "orbyte-vercel-test-"));
  shellPath = join(tempDir, "_shell.html");
  await writeFile(
    shellPath,
    '<!doctype html><html><head><meta property="csp-nonce" nonce="__NEXUS_CSP_NONCE__" /><title>Orbyte</title></head><body>app</body></html>',
  );
  api.server = createServer(apiHandler);
  await new Promise((ready) => api.server.listen(0, "127.0.0.1", ready));
  api.origin = `http://127.0.0.1:${api.server.address().port}`;
});

beforeEach(() => {
  api.seen = [];
  api.mode = {};
  edge = createVercelEdge({ shellUrl: new URL(`file://${shellPath}`) });
});

after(async () => {
  if (api.server) await new Promise((done) => api.server.close(done));
});

test("vercel.json wires frontend build, static security headers and catch-all route", async () => {
  const config = JSON.parse(await readFile(join(repo, "vercel.json"), "utf8"));
  assert.equal(config.outputDirectory, "frontend/dist");
  assert.equal(config.functions["api/edge.js"].includeFiles, "api/_shell.html");
  assert.ok(config.functions["api/edge.js"].maxDuration >= 100);
  assert.deepEqual(config.routes.slice(-2), [
    { handle: "filesystem" },
    { src: "/(.*)", dest: "/api/edge?__orbyte_edge_path=/$1" },
  ]);

  const template = (name) => readFile(join(repo, "deploy", "web", "templates", name), "utf8");
  const appPolicy = /Content-Security-Policy "([^"]+)"/.exec(await template("csp-app.inc"))[1];
  const common = await template("headers-common.inc.template");
  const expectedCommon = [...common.matchAll(/add_header (\S+) "([^"]+)" always;/g)];

  const headerRoutes = config.routes.slice(0, -2);
  assert.equal(headerRoutes.length, 2);
  for (const rule of headerRoutes) {
    assert.equal(rule.continue, true, rule.src);
    for (const [, name, value] of expectedCommon) {
      assert.equal(rule.headers[name], value, `${rule.src} -> ${name}`);
    }
    assert.equal(rule.headers["Content-Security-Policy"], appPolicy, rule.src);
    assert.deepEqual(rule.transforms, [
      {
        type: "response.headers",
        op: "delete",
        target: { key: "Access-Control-Allow-Origin" },
      },
    ]);
  }
});

test("rewritten HTML routes inject a fresh CSP style nonce and public-demo marker", async () => {
  const first = await callEdge("GET", "/api/edge?__orbyte_edge_path=/");
  const second = await callEdge("GET", "/api/edge?about=doc-1&__orbyte_edge_path=/w/samples/ask");
  for (const res of [first, second]) {
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("cache-control"), "no-cache");
    const csp = res.headers.get("content-security-policy") || "";
    const nonce = /style-src 'self' 'nonce-([0-9a-f]{32})'/.exec(csp)?.[1];
    assert.ok(nonce, csp);
    assert.ok(res.text.includes(`nonce="${nonce}"`));
    assert.ok(!res.text.includes("__NEXUS_CSP_NONCE__"));
    assert.ok(res.text.includes('<meta name="orbyte-public-demo" content="1" />'));
    assert.match(csp, /script-src 'self';/);
  }
  assert.notEqual(
    first.headers.get("content-security-policy"),
    second.headers.get("content-security-policy"),
  );
});

test("direct /api/edge without rewrite path, dotfiles and missing named files return 404", async () => {
  for (const path of [
    "/api/edge",
    "/api/edge?__orbyte_edge_path=/.env",
    "/api/edge?__orbyte_edge_path=/x/.git/config",
    "/api/edge?__orbyte_edge_path=/assets/missing-000.js",
    "/api/edge?__orbyte_edge_path=/missing.png",
  ]) {
    const res = await callEdge("GET", path);
    assert.equal(res.status, 404, path);
    assert.equal(res.headers.get("x-frame-options"), "DENY");
  }
  assert.equal(api.seen.length, 0);
});

test("rewritten API calls forward query parameters, edge key and Vercel client IP", async () => {
  const res = await callEdge("GET", "/api/edge?limit=25&__orbyte_edge_path=/v1/documents", {
    headers: {
      "x-vercel-forwarded-for": "198.51.100.42",
      "x-forwarded-for": "203.0.113.9, 10.0.0.1",
      "x-request-id": "vercel-req-1",
    },
  });
  assert.equal(res.status, 200);
  assert.equal(api.seen.length, 1);
  assert.equal(api.seen[0].url, "/v1/documents?limit=25");
  assert.equal(api.seen[0].headers["x-nexus-edge-key"], EDGE_KEY);
  assert.equal(api.seen[0].headers["x-nexus-edge-client"], "198.51.100.42");
  assert.equal(api.seen[0].headers["x-forwarded-for"], "198.51.100.42");
  assert.equal(api.seen[0].headers["x-request-id"], "vercel-req-1");

  const jwks = await callEdge("GET", "/api/edge?__orbyte_edge_path=/.well-known/jwks.json");
  assert.equal(jwks.status, 200);
});

test("read-only rules, SSE streaming and visitor session work through Vercel rewrites", async () => {
  const denied = await callEdge("POST", "/api/edge?__orbyte_edge_path=/v1/documents", {
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  assert.equal(denied.status, 403);
  assert.equal(JSON.parse(denied.text).code, "demo_read_only");

  const sse = await callEdge(
    "POST",
    `/api/edge?__orbyte_edge_path=/v1/conversations/${CONVERSATION}/messages`,
    { headers: { Accept: "text/event-stream", "Content-Type": "application/json" }, body: "{}" },
  );
  assert.equal(sse.status, 200);
  assert.match(sse.headers.get("content-type") || "", /text\/event-stream/);
  assert.equal(sse.text, "event: delta\ndata: streamed\n\nevent: answer\ndata: done\n\n");

  api.seen = [];
  const start = await callEdge("POST", "/api/edge?__orbyte_edge_path=/try-demo/session", {
    headers: {
      Origin: "https://orbyte-demo.vercel.app",
      "Sec-Fetch-Site": "same-origin",
      "x-vercel-forwarded-for": "198.51.100.77",
    },
  });
  assert.equal(start.status, 303);
  assert.equal(start.headers.get("location"), "/w/samples/ask");
  assert.equal(start.setCookies.length, 2);
  assert.equal(api.seen[0].headers["x-nexus-edge-client"], "198.51.100.77");
});

test("falls back to process.env when Vercel passes a non-env context object", async () => {
  const prev = {};
  const injected = baseEnv();
  for (const [k, v] of Object.entries(injected)) {
    prev[k] = process.env[k];
    process.env[k] = v;
  }
  try {
    const req = new Request("https://orbyte-demo.vercel.app/api/edge?__orbyte_edge_path=/readyz");
    const res = await edge.fetch(req, { waitUntil() {} });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { status: "ready" });
  } finally {
    for (const [k, v] of Object.entries(prev)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  }
});

test("vercel/assemble.mjs moves index.html out of dist into api/_shell.html and copies try-demo.css", async () => {
  const work = await mkdtemp(join(tmpdir(), "orbyte-vercel-assemble-"));
  const dist = join(work, "dist");
  await mkdir(join(dist, "assets"), { recursive: true });
  await writeFile(
    join(dist, "index.html"),
    '<!doctype html><html><head><meta property="csp-nonce" nonce="__NEXUS_CSP_NONCE__" /></head></html>',
  );

  // Run assemble.mjs against the temporary dist while checking it updates api/_shell.html cleanly.
  const apiShell = join(repo, "api", "_shell.html");
  const prevShell = await readFile(apiShell).catch(() => null);
  try {
    await execFileAsync("node", [join(here, "assemble.mjs"), dist], { cwd: repo });
    await assert.rejects(() => stat(join(dist, "index.html")));
    const css = await readFile(join(dist, "try-demo.css"), "utf8");
    assert.ok(css.includes("--accent:"));
    const moved = await readFile(apiShell, "utf8");
    assert.ok(moved.includes("__NEXUS_CSP_NONCE__"));
  } finally {
    if (prevShell !== null) await writeFile(apiShell, prevShell);
    else await rm(apiShell, { force: true });
  }
});
