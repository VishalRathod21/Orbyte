// Tests of the cloud demo's edge worker, through real HTTP on both sides:
//
//   node --test deploy/cloud-demo/pages/
//
// browser -> local-server.mjs (stand-in for Cloudflare Pages) -> _worker.js -> a fake API.
import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, before, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";

import { assetsFrom, serve } from "./local-server.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const EDGE_KEY = `edge-${"k".repeat(40)}`; // a stand-in, not a credential
const HOST_PASSWORD = "host-password-for-tests";
const CONVERSATION = "018f3f4e-0000-7000-8000-000000000001";

// ----------------------------------------------------------------------------- the fake API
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
    if (api.mode.htmlError) {
      res.writeHead(api.mode.htmlError, { "Content-Type": "text/html" });
      return res.end("<html>host error page</html>");
    }
    if (path === "/readyz") return send(200, { status: "ready" });
    if (path === "/v1/me") return send(200, { user: "x" }, { "Cache-Control": "private" });
    if (path === "/v1/tenant") return send(200, { slug: "samples" });
    if (path === "/v1/broken") {
      return send(503, { status: 503, code: "provider_circuit_open" }, {
        "Content-Type": "application/problem+json",
        "Retry-After": "30",
      });
    }
    if (path === "/v1/redirect") {
      res.writeHead(302, { Location: "https://elsewhere.example/" });
      return res.end();
    }
    if (path === "/v1/auth/login") {
      if (JSON.parse(body).password !== HOST_PASSWORD) return send(401, { status: 401 });
      api.mode.logins = (api.mode.logins ?? 0) + 1;
      return send(200, { access_token: `host-token-${api.mode.logins}`, expires_in: 900 }, {
        "Set-Cookie": ["nexus_refresh=HOST-REFRESH; Path=/v1/auth; HttpOnly"],
      });
    }
    if (path === "/v1/invitations" && req.method === "POST") {
      if (api.mode.revokeFirstToken && req.headers.authorization === "Bearer host-token-1") {
        return send(401, { status: 401 });
      }
      if (api.mode.invitationFails) return send(500, { status: 500 });
      return send(201, { invitation: { id: "i" }, token: "one-time-invitation-token" });
    }
    if (path === "/v1/invitations/accept") {
      if (api.mode.acceptLimited) return send(429, { status: 429 }, { "Retry-After": "120" });
      const membership = { id: "t", slug: "samples", name: "Samples", role: api.mode.acceptedRole || "viewer" };
      const grant = {
        access_token: "VISITOR-ACCESS-TOKEN",
        expires_in: 900,
        tenant: api.mode.acceptedTenant || membership,
        tenants: api.mode.acceptedTenants || [membership],
      };
      if (api.mode.acceptedUnreadable) {
        res.writeHead(200, {
          "Content-Type": "application/json",
          "Set-Cookie": ["__Secure-nexus_refresh=r1; Path=/v1/auth", "__Host-nexus_csrf=c1; Path=/"],
        });
        return res.end("not json");
      }
      return send(200, grant, {
        "Set-Cookie": [
          "__Secure-nexus_refresh=r1; Path=/v1/auth; HttpOnly; Secure; SameSite=Strict",
          "__Host-nexus_csrf=c1, with a comma; Path=/; Secure; SameSite=Strict",
        ],
      });
    }
    if (path === "/v1/auth/refresh") {
      return send(200, { access_token: "a" }, {
        "Set-Cookie": ["__Secure-nexus_refresh=r2; Path=/v1/auth", "__Host-nexus_csrf=c2; Path=/"],
      });
    }
    if (path === `/v1/conversations/${CONVERSATION}/messages`) {
      res.writeHead(200, { "Content-Type": "text/event-stream", "X-Accel-Buffering": "no" });
      res.write("event: delta\ndata: one\n\n");
      api.mode.finishStream = () => res.end("event: answer\ndata: done\n\n");
      return undefined;
    }
    return send(200, { ok: true });
  });
}

// ------------------------------------------------------------------------------- the site
let site;
let siteOrigin;
let dist;
let build = 0;

const baseEnv = () => ({
  ORBYTE_API_ORIGIN: api.origin,
  ORBYTE_EDGE_KEY: EDGE_KEY,
  ORBYTE_DEMO_TENANT_SLUG: "samples",
  ORBYTE_DEMO_HOST_EMAIL: "demo-host@example.com",
  ORBYTE_DEMO_HOST_PASSWORD: HOST_PASSWORD,
  ORBYTE_DEMO_GUEST_EMAIL_DOMAIN: "visitors.example.com",
});

async function start(envOverrides = {}) {
  if (site) await new Promise((done) => site.close(done));
  // A fresh module instance: the worker keeps the host token and readiness in module state.
  const { default: worker } = await import(`./_worker.js?instance=${++build}`);
  site = await serve(worker, { ...baseEnv(), ...envOverrides, ASSETS: assetsFrom(dist) }, 0);
  siteOrigin = `http://127.0.0.1:${site.address().port}`;
}

function http(method, path, { headers = {}, body } = {}) {
  return new Promise((resolve, reject) => {
    // Node frames a body by itself only for POST, PUT and PATCH: state the length otherwise.
    const framed = Object.keys(headers).some((h) => /^(content-length|transfer-encoding)$/i.test(h));
    const all = body !== undefined && !framed ? { ...headers, "Content-Length": Buffer.byteLength(body) } : headers;
    const req = httpRequest(siteOrigin + path, { method, headers: all }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () =>
        resolve({ status: res.statusCode, headers: res.headers, text: Buffer.concat(chunks).toString("utf8") }),
      );
    });
    req.on("error", reject);
    req.end(body);
  });
}

before(async () => {
  dist = await mkdtemp(join(tmpdir(), "orbyte-pages-test-"));
  await mkdir(join(dist, "assets"));
  await writeFile(
    join(dist, "index.html"),
    '<!doctype html><html><head><meta property="csp-nonce" nonce="__NEXUS_CSP_NONCE__" /></head><body>app</body></html>',
  );
  await writeFile(join(dist, "assets", "app-abc123.js"), "console.log(1)");
  await writeFile(join(dist, "favicon.svg"), "<svg/>");
  await writeFile(join(dist, "try-demo.css"), "body{}");
  await writeFile(join(dist, ".secret"), "never served");
  api.server = createServer(apiHandler);
  await new Promise((ready) => api.server.listen(0, "127.0.0.1", ready));
  api.origin = `http://127.0.0.1:${api.server.address().port}`;
});

beforeEach(async () => {
  api.seen = [];
  api.mode = {};
  await start();
});

after(async () => {
  if (site) await new Promise((done) => site.close(done));
  if (api.server) await new Promise((done) => api.server.close(done));
});

const COMMON = {
  "x-content-type-options": "nosniff",
  "referrer-policy": "same-origin",
  "x-frame-options": "DENY",
  "cross-origin-opener-policy": "same-origin",
  "cross-origin-resource-policy": "same-origin",
  "strict-transport-security": "max-age=31536000",
};
function assertCommonHeaders(res) {
  for (const [name, value] of Object.entries(COMMON)) assert.equal(res.headers[name], value, name);
  assert.match(res.headers["permissions-policy"], /camera=\(\)/);
  assert.equal(res.headers["access-control-allow-origin"], undefined);
}

// --------------------------------------------------------------------- headers stay in step
test("the policies are the web container's, word for word", async () => {
  const template = (name) => readFile(join(here, "..", "..", "web", "templates", name), "utf8");
  const policy = (text) => /Content-Security-Policy "([^"]+)"/.exec(text)[1];
  const appPolicy = policy(await template("csp-app.inc"));
  const page = await http("GET", "/favicon.svg");
  assert.equal(page.headers["content-security-policy"], appPolicy);
  const apiResponse = await http("GET", "/v1/me");
  assert.equal(apiResponse.headers["content-security-policy"], policy(await template("csp-api.inc")));
  const html = await http("GET", "/");
  const nonce = /nonce-([0-9a-f]+)'/.exec(html.headers["content-security-policy"])[1];
  assert.equal(
    html.headers["content-security-policy"],
    policy(await template("csp-html.inc")).replace("$request_id", nonce),
  );
  // The common headers, and the copy in _headers for the files served without the worker.
  const common = await template("headers-common.inc.template");
  const staticHeaders = await readFile(join(here, "static", "_headers"), "utf8");
  for (const [, name, value] of common.matchAll(/add_header (\S+) "([^"]+)" always;/g)) {
    assert.equal(page.headers[name.toLowerCase()], value, name);
    assert.ok(staticHeaders.includes(`  ${name}: ${value}\n`), `_headers: ${name}`);
  }
  assert.ok(staticHeaders.includes(`  Content-Security-Policy: ${appPolicy}\n`));
  assert.ok(staticHeaders.includes("  ! Access-Control-Allow-Origin\n"));
});

// ----------------------------------------------------------------------------------- static
test("the app's HTML gets a fresh style nonce in the header and in the document", async () => {
  const first = await http("GET", "/");
  const second = await http("GET", "/w/samples/ask?x=1");
  for (const res of [first, second]) {
    assert.equal(res.status, 200);
    assertCommonHeaders(res);
    assert.equal(res.headers["cache-control"], "no-cache");
    assert.match(res.headers["content-type"], /^text\/html/);
    const nonce = /style-src 'self' 'nonce-([0-9a-f]{32})'/.exec(res.headers["content-security-policy"])[1];
    assert.ok(res.text.includes(`nonce="${nonce}"`));
    assert.ok(!res.text.includes("__NEXUS_CSP_NONCE__"));
    assert.ok(res.text.includes('<meta name="orbyte-public-demo" content="1" />'));
    assert.match(res.headers["content-security-policy"], /script-src 'self';/); // scripts: no nonce
  }
  assert.notEqual(first.headers["content-security-policy"], second.headers["content-security-policy"]);
});

test("files are served or answered 404, never with the app's HTML", async () => {
  const icon = await http("GET", "/favicon.svg");
  assert.equal(icon.status, 200);
  assert.equal(icon.headers["cache-control"], "no-cache");
  assertCommonHeaders(icon);
  const asset = await http("GET", "/assets/app-abc123.js");
  assert.equal(asset.headers["cache-control"], "public, max-age=31536000, immutable");
  for (const path of ["/assets/gone-000000.js", "/missing.png", "/.secret", "/x/.git/config", "/.env"]) {
    const res = await http("GET", path);
    assert.equal(res.status, 404, path);
    assert.ok(!res.text.includes("app"), path);
    assertCommonHeaders(res);
  }
  assert.equal((await http("POST", "/")).status, 405);
  assert.equal(api.seen.length, 0);
});

test("liveness answers without the API", async () => {
  await start({ ORBYTE_API_ORIGIN: "http://127.0.0.1:1" });
  const res = await http("GET", "/_web/healthz");
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(res.text), { status: "ok", service: "web" });
});

// -------------------------------------------------------------------------------------- API
test("an API call is passed on with the edge key and the visitor's real address", async () => {
  const res = await http("GET", "/v1/me?expand=1", {
    headers: {
      Authorization: "Bearer visitor",
      Cookie: "__Host-nexus_csrf=c1",
      "X-Forwarded-For": "203.0.113.9",
      "CF-Connecting-IP": "203.0.113.9",
      "X-Real-IP": "203.0.113.9",
      Forwarded: "for=203.0.113.9",
      "X-Nexus-Edge-Key": "sent-by-the-client",
      "X-Nexus-Edge-Client": "203.0.113.9",
      "X-Request-ID": "req-123",
    },
  });
  assert.equal(res.status, 200);
  assertCommonHeaders(res);
  assert.equal(res.headers["cache-control"], "private"); // the API's own value is kept
  const [seen] = api.seen;
  assert.equal(seen.url, "/v1/me?expand=1");
  assert.equal(seen.headers["x-nexus-edge-key"], EDGE_KEY);
  assert.equal(seen.headers["x-forwarded-for"], "127.0.0.1"); // the socket, not the client's claim
  assert.equal(seen.headers["x-nexus-edge-client"], "127.0.0.1");
  assert.equal(seen.headers["x-forwarded-proto"], "https");
  assert.equal(seen.headers["x-forwarded-host"], new URL(siteOrigin).host);
  assert.equal(seen.headers["x-real-ip"], undefined);
  assert.equal(seen.headers.forwarded, undefined);
  assert.equal(seen.headers.authorization, "Bearer visitor");
  assert.equal(seen.headers.cookie, "__Host-nexus_csrf=c1");
  assert.equal(seen.headers["x-request-id"], "req-123");
  assert.equal((await http("GET", "/v1/tenant")).headers["cache-control"], "no-store");
});

test("everything outside the read-only allow-list is refused before it reaches the API", async () => {
  const refused = [
    ["POST", "/v1/documents"],
    ["DELETE", `/v1/documents/${CONVERSATION}`],
    ["POST", "/v1/auth/login"],
    ["POST", "/v1/auth/signup"],
    ["POST", "/v1/auth/switch-tenant"],
    ["POST", "/v1/me/password"],
    ["POST", "/v1/invitations"],
    ["POST", "/v1/invitations/accept"],
    ["PATCH", "/v1/tenant"],
    ["POST", `/v1/agents/${CONVERSATION}/runs`],
    ["POST", `/v1/approvals/${CONVERSATION}/decision`],
    ["POST", "/v1/evaluations"],
    ["POST", "/v1/tools"],
    ["POST", "/v1/api-keys"],
    ["POST", "/v1/llm/chat"],
    ["PUT", "/v1/anything"],
    ["POST", `/v1/conversations/${CONVERSATION}/messages/extra`],
    ["POST", "/v1/conversations/not-an-id/messages"],
    ["POST", "/readyz"],
    ["GET", "/v1/members"],
    ["GET", "/v1/members?limit=200"],
    ["GET", `/v1/members/${CONVERSATION}`],
    ["GET", "/v1/invitations"],
  ];
  for (const [method, path] of refused) {
    const res = await http(method, path, { headers: { "Content-Type": "application/json" }, body: "{}" });
    assert.equal(res.status, 403, `${method} ${path}`);
    assert.equal(res.headers["content-type"], "application/problem+json");
    assert.equal(JSON.parse(res.text).code, "demo_read_only");
    assertCommonHeaders(res);
  }
  assert.equal(api.seen.length, 0);
});

test("reading, asking and keeping the session alive pass", async () => {
  const body = JSON.stringify({ question: "What is the refund window?" });
  const headers = { "Content-Type": "application/json" };
  for (const [method, path] of [
    ["GET", "/v1/documents"],
    ["GET", "/v1/membersX"],
    ["GET", "/.well-known/jwks.json"],
    ["POST", "/v1/conversations"],
    ["PATCH", `/v1/conversations/${CONVERSATION}`],
    ["DELETE", `/v1/conversations/${CONVERSATION}`],
    ["POST", "/v1/rag/query"],
    ["POST", "/v1/auth/logout"],
  ]) {
    const res = await http(method, path, method === "GET" ? {} : { headers, body });
    assert.equal(res.status, 200, `${method} ${path}`);
  }
  assert.equal(api.seen.length, 8);
  assert.equal(api.seen[3].body, body);
});

test("a body over the limit is refused, whatever its length header says", async () => {
  const big = "x".repeat(64 * 1024 + 1);
  const declared = await http("POST", "/v1/rag/query", { headers: { "Content-Length": String(big.length) }, body: big });
  assert.equal(declared.status, 413);
  const chunked = await http("POST", "/v1/rag/query", { headers: { "Transfer-Encoding": "chunked" }, body: big });
  assert.equal(chunked.status, 413);
  assert.equal(api.seen.length, 0);
});

test("both session cookies survive the proxy, one header each", async () => {
  const res = await http("POST", "/v1/auth/refresh", { headers: { "X-CSRF-Token": "c1" }, body: "" });
  assert.deepEqual(res.headers["set-cookie"], [
    "__Secure-nexus_refresh=r2; Path=/v1/auth",
    "__Host-nexus_csrf=c2; Path=/",
  ]);
  assert.equal(api.seen[0].headers["x-csrf-token"], "c1");
});

test("an answer is streamed as it is produced", async () => {
  const firstChunk = await new Promise((resolve, reject) => {
    const req = httpRequest(
      `${siteOrigin}/v1/conversations/${CONVERSATION}/messages`,
      { method: "POST", headers: { Accept: "text/event-stream", "Content-Type": "application/json" } },
      (res) => {
        assert.match(res.headers["content-type"], /text\/event-stream/);
        res.once("data", (chunk) => {
          resolve(chunk.toString("utf8"));
          api.mode.finishStream(); // only now does the API finish
          res.resume();
        });
      },
    );
    req.on("error", reject);
    req.end("{}");
  });
  assert.equal(firstChunk, "event: delta\ndata: one\n\n");
});

test("the API's own errors pass through; its host's error pages do not", async () => {
  const own = await http("GET", "/v1/broken");
  assert.equal(own.status, 503);
  assert.equal(JSON.parse(own.text).code, "provider_circuit_open");
  assert.equal(own.headers["retry-after"], "30");

  assert.equal((await http("GET", "/v1/redirect")).status, 502);

  api.mode.htmlError = 503;
  const hostPage = await http("GET", "/v1/me");
  assert.equal(hostPage.status, 502);
  assert.equal(hostPage.headers["content-type"], "application/problem+json");
  assert.equal(JSON.parse(hostPage.text).detail, "The Orbyte API is not reachable.");
  assert.ok(!hostPage.text.includes("host error page"));

  await start({ ORBYTE_API_ORIGIN: "http://127.0.0.1:1" });
  const down = await http("GET", "/v1/me", { headers: { "X-Request-ID": "trace-me" } });
  assert.equal(down.status, 502);
  assert.equal(JSON.parse(down.text).request_id, "trace-me");
  assertCommonHeaders(down);
});

test("readiness is asked of the API at most once in five seconds", async () => {
  for (let i = 0; i < 4; i += 1) assert.equal((await http("GET", "/readyz")).status, 200);
  assert.equal(api.seen.filter((r) => r.url === "/readyz").length, 1);
});

test("an unconfigured site says so and calls nothing", async () => {
  await start({ ORBYTE_EDGE_KEY: "" });
  const res = await http("GET", "/v1/me");
  assert.equal(res.status, 503);
  assert.equal(JSON.parse(res.text).code, "demo_not_configured");
  const session = await http("POST", "/try-demo/session", { headers: { Origin: siteOrigin } });
  assert.equal(session.status, 503);
  assert.equal(api.seen.length, 0);
  assert.equal((await http("GET", "/")).status, 200); // the static site still works
});

test("a plain-http API origin is refused unless it is this machine", async () => {
  for (const origin of ["http://api.example.com", "ftp://127.0.0.1", "not a url"]) {
    await start({ ORBYTE_API_ORIGIN: origin });
    const res = await http("GET", "/v1/me");
    assert.equal(res.status, 503, origin);
    assert.equal(JSON.parse(res.text).code, "demo_not_configured");
  }
});

// --------------------------------------------------------------------------- visitor entry
const sameSite = () => ({ Origin: siteOrigin, "Sec-Fetch-Site": "same-origin" });

test("the entry page is static HTML with no script and no inline style", async () => {
  const res = await http("GET", "/try-demo");
  assert.equal(res.status, 200);
  assertCommonHeaders(res);
  assert.match(res.headers["content-security-policy"], /^default-src 'self'; script-src 'self'; style-src 'self';/);
  assert.equal(res.headers["cache-control"], "no-store");
  assert.ok(res.text.includes('<form method="post" action="/try-demo/session">'));
  assert.ok(!/<script|style=|<style|onclick/i.test(res.text));
  // Retrieval-only, in the words the app itself shows; nothing about a provider writing answers.
  assert.ok(res.text.includes("This demo is retrieval-only."));
  assert.ok(res.text.includes('"Answer not generated — no inference model configured"'));
  assert.ok(res.text.includes("not AI-generated text"));
  assert.ok(res.text.includes("are not sent to any model provider"));
  assert.ok(!/external model provider|answers, when available|written by|check every answer/i.test(res.text));
  assert.equal(api.seen.length, 0);
});

test("starting the demo gives the visitor an own viewer account through an invitation", async () => {
  const res = await http("POST", "/try-demo/session", {
    headers: { ...sameSite(), Cookie: "visitor-cookie=1", Authorization: "Bearer visitor-supplied" },
  });
  assert.equal(res.status, 303);
  assert.equal(res.headers.location, "/w/samples/ask");
  assert.equal(res.headers["cache-control"], "no-store");
  assertCommonHeaders(res);
  assert.deepEqual(res.headers["set-cookie"], [
    "__Secure-nexus_refresh=r1; Path=/v1/auth; HttpOnly; Secure; SameSite=Strict",
    "__Host-nexus_csrf=c1, with a comma; Path=/; Secure; SameSite=Strict",
  ]);
  // Nothing of the host's session and no token reaches the browser.
  assert.equal(res.text, "");
  assert.ok(!JSON.stringify(res.headers).includes("HOST-REFRESH"));

  const [login, invitation, accept] = api.seen;
  assert.equal(api.seen.length, 3);
  assert.deepEqual(JSON.parse(login.body), {
    email: "demo-host@example.com",
    password: HOST_PASSWORD,
    tenant_slug: "samples",
  });
  assert.equal(invitation.headers.authorization, "Bearer host-token-1");
  const invited = JSON.parse(invitation.body);
  assert.equal(invited.role, "viewer");
  assert.match(invited.email, /^visitor-[0-9a-f]{24}@visitors\.example\.com$/);
  const accepted = JSON.parse(accept.body);
  assert.equal(accepted.token, "one-time-invitation-token");
  assert.ok(accepted.password.length >= 40);
  assert.equal(accepted.full_name, "Demo visitor");
  for (const request of api.seen) {
    assert.equal(request.headers["x-nexus-edge-key"], EDGE_KEY);
    assert.equal(request.headers["x-forwarded-for"], "127.0.0.1");
    assert.equal(request.headers["x-nexus-edge-client"], "127.0.0.1");
    assert.equal(request.headers.cookie, undefined); // the visitor's cookies are not passed on
    assert.notEqual(request.headers.authorization, "Bearer visitor-supplied");
  }
  assert.equal(accept.headers.authorization, undefined);
});

test("each visitor gets a different account; the host signs in once", async () => {
  await http("POST", "/try-demo/session", { headers: sameSite() });
  await http("POST", "/try-demo/session", { headers: sameSite() });
  const invitations = api.seen.filter((r) => r.url === "/v1/invitations");
  const accepts = api.seen.filter((r) => r.url === "/v1/invitations/accept");
  assert.equal(api.seen.filter((r) => r.url === "/v1/auth/login").length, 1);
  assert.notEqual(JSON.parse(invitations[0].body).email, JSON.parse(invitations[1].body).email);
  assert.notEqual(JSON.parse(accepts[0].body).password, JSON.parse(accepts[1].body).password);
});

test("a revoked host token is replaced once", async () => {
  api.mode.revokeFirstToken = true;
  const res = await http("POST", "/try-demo/session", { headers: sameSite() });
  assert.equal(res.status, 303);
  assert.equal(api.seen.filter((r) => r.url === "/v1/auth/login").length, 2);
});

test("only this site's own page can start a session", async () => {
  for (const headers of [
    {},
    { Origin: "https://evil.example" },
    { Origin: siteOrigin, "Sec-Fetch-Site": "cross-site" },
    { "Sec-Fetch-Site": "same-origin" },
    { Origin: "null" },
  ]) {
    const res = await http("POST", "/try-demo/session", { headers });
    assert.equal(res.status, 403, JSON.stringify(headers));
    assert.equal(res.headers["set-cookie"], undefined);
  }
  const get = await http("GET", "/try-demo/session");
  assert.equal(get.status, 405);
  assert.equal(api.seen.length, 0);
});

test("a failed start explains itself and sets no cookie", async () => {
  api.mode.acceptLimited = true;
  const limited = await http("POST", "/try-demo/session", { headers: sameSite() });
  assert.equal(limited.status, 429);
  assert.equal(limited.headers["retry-after"], "120");
  assert.match(limited.text, /Too many demo sessions/);
  assert.equal(limited.headers["set-cookie"], undefined);

  api.mode = { invitationFails: true };
  const failed = await http("POST", "/try-demo/session", { headers: sameSite() });
  assert.equal(failed.status, 503);
  assert.match(failed.text, /takes about a minute to wake up/);
  assert.ok(!failed.text.includes(HOST_PASSWORD));

  await start({ ORBYTE_DEMO_HOST_PASSWORD: "wrong-password" });
  const badHost = await http("POST", "/try-demo/session", { headers: sameSite() });
  assert.equal(badHost.status, 503);
  assert.equal(badHost.headers["set-cookie"], undefined);
});

test("a session that is not a viewer of the demo workspace alone is never handed over", async () => {
  const other = { id: "o", slug: "other", name: "Other", role: "viewer" };
  const demo = { id: "t", slug: "samples", name: "Samples", role: "viewer" };
  const cases = [
    { acceptedRole: "member" },
    { acceptedRole: "admin" },
    { acceptedTenant: other, acceptedTenants: [other] },
    { acceptedTenants: [demo, other] },
    { acceptedTenants: [] },
    { acceptedTenant: "samples" }, // not an object
    { acceptedUnreadable: true },
  ];
  for (const mode of cases) {
    Object.assign(api.mode, mode);
    const res = await http("POST", "/try-demo/session", { headers: sameSite() });
    assert.equal(res.status, 503, JSON.stringify(mode));
    assert.equal(res.headers["set-cookie"], undefined, JSON.stringify(mode));
    assert.equal(res.headers.location, undefined);
    assert.ok(!res.text.includes("VISITOR-ACCESS-TOKEN"));
    assertCommonHeaders(res);
    for (const key of Object.keys(mode)) delete api.mode[key];
  }
  const ok = await http("POST", "/try-demo/session", { headers: sameSite() });
  assert.equal(ok.status, 303);
});
