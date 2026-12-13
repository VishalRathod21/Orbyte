// Checks a running Orbyte public demo from the outside, as a visitor would use it:
//
//   node deploy/cloud-demo/verify_demo.mjs https://<your-site>.vercel.app
//
// It starts one visitor session (creating one visitor account), asks one question and tries
// the things a visitor must not be able to do. It changes nothing else. Exit status 0 means
// every check passed.
//
// Optional, to also check the API's own address (it must refuse everyone but the site):
//   ORBYTE_VERIFY_API_URL=https://<name>.onrender.com
//
// Needs Node 20 or newer. No dependencies.
const site = (process.argv[2] ?? "").replace(/\/$/, "");
if (!/^https?:\/\//.test(site)) {
  console.error("usage: node verify_demo.mjs https://<site>");
  process.exit(2);
}
const slowOk = process.argv.includes("--allow-slow");
const results = [];
const timings = {};

function check(name, ok, detail = "") {
  results.push({ name, ok });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? `  (${detail})` : ""}`);
}

async function timed(label, action) {
  const start = performance.now();
  try {
    return await action();
  } finally {
    timings[label] = Math.round(performance.now() - start);
  }
}

function cookieJar(response, jar) {
  for (const line of response.headers.getSetCookie()) {
    const [pair] = line.split(";");
    const at = pair.indexOf("=");
    jar.set(pair.slice(0, at).trim(), { value: pair.slice(at + 1), line });
  }
  return jar;
}
const cookieHeader = (jar) => [...jar].map(([name, c]) => `${name}=${c.value}`).join("; ");

const COMMON = {
  "x-content-type-options": "nosniff",
  "referrer-policy": "same-origin",
  "x-frame-options": "DENY",
  "cross-origin-opener-policy": "same-origin",
  "cross-origin-resource-policy": "same-origin",
};
function securityHeaders(response) {
  const missing = Object.entries(COMMON).filter(([n, v]) => response.headers.get(n) !== v);
  if (site.startsWith("https://") && !response.headers.get("strict-transport-security")) {
    missing.push(["strict-transport-security"]);
  }
  if (response.headers.get("access-control-allow-origin")) missing.push(["no CORS header"]);
  return missing.map(([n]) => n);
}

async function startSession() {
  const response = await fetch(`${site}/try-demo/session`, {
    method: "POST",
    redirect: "manual",
    headers: { Origin: site, "Sec-Fetch-Site": "same-origin" },
  });
  return { response, jar: cookieJar(response, new Map()) };
}

async function signIn(jar) {
  const csrf = [...jar].find(([name]) => name.endsWith("nexus_csrf"))?.[1].value;
  const response = await fetch(`${site}/v1/auth/refresh`, {
    method: "POST",
    headers: {
      Cookie: cookieHeader(jar),
      "X-CSRF-Token": csrf ?? "",
      Origin: site,
      "Sec-Fetch-Site": "same-origin",
      Accept: "application/json",
    },
  });
  cookieJar(response, jar);
  return { response, grant: response.ok ? await response.json() : null };
}

async function main() {
  // ---------------------------------------------------------------- the static site
  const home = await timed("home page", () => fetch(`${site}/`));
  const html = await home.text();
  const csp = home.headers.get("content-security-policy") ?? "";
  const nonce = /style-src 'self' 'nonce-([0-9a-f]{32})'/.exec(csp)?.[1];
  check("home page loads", home.status === 200 && html.includes("<title>Orbyte"));
  check("HTML has a style nonce that matches its policy", Boolean(nonce) && html.includes(`nonce="${nonce}"`));
  check("scripts get no nonce and no inline allowance", /script-src 'self';/.test(csp) && !csp.includes("unsafe"));
  check("security headers on HTML", securityHeaders(home).length === 0, securityHeaders(home).join(", "));
  const second = await fetch(`${site}/w/any/ask`);
  check("every HTML response has a different nonce", second.headers.get("content-security-policy") !== csp);
  check("the page says it is the public demo", html.includes('name="orbyte-public-demo"'));
  const asset = /\/assets\/[A-Za-z0-9_.-]+\.js/.exec(html)?.[0];
  if (asset) {
    const js = await fetch(site + asset);
    check("hashed assets are cached for a year, with headers", js.status === 200
      && /immutable/.test(js.headers.get("cache-control") ?? "") && securityHeaders(js).length === 0,
      securityHeaders(js).join(", "));
  }
  const missing = await fetch(`${site}/assets/not-a-real-file-000.js`);
  check("a missing file is a 404, not the app", missing.status === 404);
  check("dotfiles are not served", (await fetch(`${site}/.env`)).status === 404);
  const health = await fetch(`${site}/_web/healthz`);
  check("edge liveness", health.status === 200);

  // ------------------------------------------------------------- entering the demo
  const entry = await fetch(`${site}/try-demo`);
  const entryHtml = await entry.text();
  check("entry page has no script and no inline style", entry.status === 200 && !/<script|style=|<style/i.test(entryHtml));
  const entryCss = await fetch(`${site}/try-demo.css`);
  check("entry page's stylesheet is served as CSS (the site output was assembled)",
    entryCss.status === 200 && /^text\/css/.test(entryCss.headers.get("content-type") ?? ""),
    `status ${entryCss.status}, ${entryCss.headers.get("content-type")}`);
  check("entry page says the demo is retrieval-only and that no answer is generated",
    /retrieval-only/.test(entryHtml) && entryHtml.includes("Answer not generated — no inference model configured"));
  check("entry page does not suggest that a model provider writes answers",
    !/external model provider|answers, when available|written by/i.test(entryHtml));
  const foreign = await fetch(`${site}/try-demo/session`, {
    method: "POST", redirect: "manual", headers: { Origin: "https://attacker.example", "Sec-Fetch-Site": "cross-site" },
  });
  check("another site cannot start a session", foreign.status === 403 && foreign.headers.getSetCookie().length === 0);

  const first = await timed("start a visitor session", startSession);
  const location = first.response.headers.get("location") ?? "";
  check("starting the demo redirects into the workspace", first.response.status === 303 && /^\/w\/[a-z0-9-]+\/ask$/.test(location),
    `status ${first.response.status}`);
  if (first.response.status !== 303) return;
  const refreshCookie = [...first.jar].find(([n]) => n.endsWith("nexus_refresh"));
  const csrfCookie = [...first.jar].find(([n]) => n.endsWith("nexus_csrf"));
  check("refresh cookie: __Secure-, HttpOnly, Secure, SameSite=Strict, path /v1/auth",
    Boolean(refreshCookie) && refreshCookie[0] === "__Secure-nexus_refresh"
      && /HttpOnly/i.test(refreshCookie[1].line) && /Secure/i.test(refreshCookie[1].line)
      && /SameSite=Strict/i.test(refreshCookie[1].line) && /Path=\/v1\/auth/i.test(refreshCookie[1].line)
      && !/Domain=/i.test(refreshCookie[1].line));
  check("CSRF cookie: __Host-, Secure, SameSite=Strict, path /",
    Boolean(csrfCookie) && csrfCookie[0] === "__Host-nexus_csrf" && /Secure/i.test(csrfCookie[1].line)
      && /SameSite=Strict/i.test(csrfCookie[1].line) && /Path=\/(;|$)/i.test(csrfCookie[1].line)
      && !/Domain=/i.test(csrfCookie[1].line));
  check("no token in the redirect", (await first.response.text()) === "");

  const { response: refreshed, grant } = await timed("sign in from the cookies", () => signIn(first.jar));
  check("the app can sign in from the cookies alone", refreshed.status === 200 && Boolean(grant?.access_token));
  if (!grant) return;
  const noCsrf = await fetch(`${site}/v1/auth/refresh`, { method: "POST", headers: { Cookie: cookieHeader(first.jar), Origin: site } });
  check("refresh without the CSRF header is refused", noCsrf.status === 403 || noCsrf.status === 401, `status ${noCsrf.status}`);

  const auth = { Authorization: `Bearer ${grant.access_token}`, Accept: "application/json" };
  const api = (path, init = {}) => fetch(site + path, { ...init, headers: { ...auth, ...(init.headers ?? {}) } });
  const post = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

  const me = await (await api("/v1/me")).json();
  check("the visitor is a viewer", me.role === "viewer", me.role);
  const forbidden = ["documents:write", "agents:run", "approvals:decide", "members:manage", "tenant:update", "apikeys:manage", "gateway:use"];
  check("the visitor has no write permission", forbidden.every((p) => !me.permissions.includes(p)),
    me.permissions.join(" "));
  check("the visitor's address is not a real one", /^visitor-[0-9a-f]{24}@/.test(me.user.email));
  const apiResponse = await api("/v1/tenant");
  check("API responses: no-store, deny-all policy, security headers",
    /no-store/.test(apiResponse.headers.get("cache-control") ?? "")
      && apiResponse.headers.get("content-security-policy") === "default-src 'none'; frame-ancestors 'none'"
      && securityHeaders(apiResponse).length === 0, securityHeaders(apiResponse).join(", "));

  // -------------------------------------------------------------------- reading and asking
  const documents = await (await api("/v1/documents?limit=100")).json();
  check("the sample documents are listed", documents.items.length >= 8, `${documents.items.length} documents`);
  const conversation = await (await post("/v1/conversations", { title: "Verification" })).json();
  check("a conversation can be created", Boolean(conversation.id));
  const stream = await timed("ask a question (first, loads the embedding model)", () =>
    fetch(`${site}/v1/conversations/${conversation.id}/messages`, {
      method: "POST",
      headers: { ...auth, Accept: "text/event-stream", "Content-Type": "application/json" },
      body: JSON.stringify({ question: "When does the Larkspur depot open on Saturdays?" }),
    }).then(async (r) => ({ status: r.status, type: r.headers.get("content-type") ?? "", text: await r.text() })));
  const events = [...stream.text.matchAll(/^event: (\w+)/gm)].map((m) => m[1]);
  check("the result arrives as an event stream", stream.status === 200 && /event-stream/.test(stream.type) && events.includes("answer"),
    `events: ${[...new Set(events)].join(", ") || stream.text.slice(0, 120)}`);
  const answerData = /^event: answer\ndata: (.*)$/m.exec(stream.text)?.[1];
  let answer = null;
  try { answer = JSON.parse(answerData ?? "null"); } catch { /* reported below */ }
  const citations = answer?.result?.citations ?? [];
  check("the retrieved passages cite the handbook", citations.some((c) => c.filename === "depot-handbook.md"),
    `status ${answer?.result?.answer?.status}, ${citations.length} passages`);
  // Retrieval-only is part of what the demo promises: a generated answer here means a model
  // route was configured, which the prepared demo must not have.
  const outcome = answer?.result?.answer ?? {};
  check("retrieval-only: no answer is generated, because no inference model is configured",
    outcome.status === "not_generated" && outcome.reason === "no_model_configured" && !outcome.text
      && !outcome.generation,
    `status ${outcome.status}, reason ${outcome.reason}`);
  await timed("ask again (model loaded)", () => post(`/v1/conversations/${conversation.id}/messages`, { question: "What is the hotel limit in 2026?" }).then((r) => r.text()));

  // ----------------------------------------------------------------- what must be refused
  const edgeRefusals = [
    ["upload a document", "POST", "/v1/documents?filename=x.md"],
    ["change the password", "POST", "/v1/me/password"],
    ["sign in with a password", "POST", "/v1/auth/login"],
    ["sign up", "POST", "/v1/auth/signup"],
    ["invite somebody", "POST", "/v1/invitations"],
    ["change the workspace", "PATCH", "/v1/tenant"],
    ["start an agent run", "POST", "/v1/agents/018f3f4e-0000-7000-8000-000000000001/runs"],
    ["create an API key", "POST", "/v1/api-keys"],
    ["list members (e-mail addresses)", "GET", "/v1/members"],
    ["list invitations", "GET", "/v1/invitations"],
  ];
  for (const [what, method, path] of edgeRefusals) {
    const r = await api(path, { method, headers: { "Content-Type": "application/json" }, body: method === "GET" ? undefined : "{}" });
    const body = await r.json().catch(() => ({}));
    check(`refused: ${what}`, r.status === 403 && body.code === "demo_read_only", `status ${r.status} ${body.code ?? ""}`);
  }
  check("an unauthenticated API call is refused", (await fetch(`${site}/v1/documents`)).status === 401);

  // ------------------------------------------------------------------ visitors are separate
  const other = await startSession();
  const otherGrant = (await signIn(other.jar)).grant;
  if (otherGrant) {
    const otherAuth = { Authorization: `Bearer ${otherGrant.access_token}` };
    const list = await (await fetch(`${site}/v1/conversations`, { headers: otherAuth })).json();
    const direct = await fetch(`${site}/v1/conversations/${conversation.id}`, { headers: otherAuth });
    check("a second visitor sees none of the first visitor's conversations",
      list.items.length === 0 && direct.status === 404, `${list.items.length} listed, direct ${direct.status}`);
    const otherMe = await (await fetch(`${site}/v1/me`, { headers: otherAuth })).json();
    check("the second visitor is a different account", otherMe.user.id !== me.user.id);
  } else {
    check("a second visitor can enter", false);
  }

  // --------------------------------------------------------------------- the API's own address
  const direct = process.env.ORBYTE_VERIFY_API_URL?.replace(/\/$/, "");
  if (direct) {
    const bare = await fetch(`${direct}/readyz`);
    check("the API refuses a caller without the edge key", bare.status === 403);
    const withToken = await fetch(`${direct}/v1/me`, { headers: auth });
    check("the API refuses a valid session without the edge key", withToken.status === 403);
    const forged = await fetch(`${direct}/v1/me`, { headers: { ...auth, "X-Nexus-Edge-Key": "guess", "X-Nexus-Edge-Client": "203.0.113.5" } });
    check("the API refuses a wrong edge key", forged.status === 403);
    check("the API's liveness answers", (await fetch(`${direct}/healthz`)).status === 200);
  }

  const ready = await fetch(`${site}/readyz`);
  check("readiness through the site", ready.status === 200, `status ${ready.status}`);
}

try {
  await main();
} catch (error) {
  check("the checks ran to the end", false, error.message);
}
console.log("\ntimings (ms):", JSON.stringify(timings));
const failed = results.filter((r) => !r.ok);
console.log(`${results.length - failed.length} of ${results.length} checks passed`);
if (!slowOk && (timings["start a visitor session"] ?? 0) > 90_000) console.log("note: starting a session took over 90 s");
process.exit(failed.length ? 1 : 0);
