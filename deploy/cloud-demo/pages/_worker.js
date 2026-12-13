// Orbyte cloud demo: the edge of the read-only public demo, as a Cloudflare Pages worker.
//
// It takes the place of the `web` container (deploy/web) for the one hosting profile that has
// no machine to run it on (deploy/cloud-demo/README.md). It keeps that container's contract:
//
//   * one origin: the app and the API are both under this site; the API is proxied, never
//     called by the browser directly, so cookies stay SameSite=Strict and there is no CORS;
//   * the same response headers, including a Content-Security-Policy with a fresh style nonce
//     for every HTML response (deploy/web/templates/*.inc are the reference);
//   * the visitor's address is set, never appended to, on the way to the API.
//
// On top of that it enforces what "read-only public demo" means, whatever the role of the
// session making the request:
//
//   * only an allow-list of API calls passes (reading, asking, and keeping a session alive);
//   * the member and invitation lists are not served (they contain e-mail addresses);
//   * sign-in, sign-up and password change are switched off: a visitor enters through
//     POST /try-demo/session, which gives every visitor an own, new viewer account by using
//     Orbyte's ordinary invitation flow with the demo host's credentials. Nothing is shared
//     between visitors, and no visitor ever learns a password.
//
// No dependencies, no build step. `export default { fetch }` is the whole interface, which is
// also what deploy/cloud-demo/pages/local-server.mjs and the tests call. Vercel's api/edge.js
// imports `createWorker` from this file with a Vercel adapter so both hosts share one policy.

const COMMON_HEADERS = {
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
  "X-Frame-Options": "DENY",
  "Cross-Origin-Opener-Policy": "same-origin",
  "Cross-Origin-Resource-Policy": "same-origin",
  "Permissions-Policy":
    "accelerometer=(), autoplay=(), camera=(), display-capture=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), midi=(), payment=(), usb=(), browsing-topics=()",
  "Strict-Transport-Security": "max-age=31536000",
};

const CSP_APP =
  "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'none'; object-src 'none'; frame-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'";
const cspHtml = (nonce) => CSP_APP.replace("style-src 'self'", `style-src 'self' 'nonce-${nonce}'`);
const CSP_API = "default-src 'none'; frame-ancestors 'none'";

const NONCE_PLACEHOLDER = "__NEXUS_CSP_NONCE__";
const DEMO_META = '<meta name="orbyte-public-demo" content="1" />';
const ENTRY_PATH = "/try-demo";
const SESSION_PATH = "/try-demo/session";
const MAX_API_BODY_BYTES = 64 * 1024; // a question; nothing a visitor may send is larger
const UPSTREAM_TIMEOUT_MS = 100_000; // waking the free API host can take about a minute
const READYZ_TTL_MS = 5_000;

// What a browser may ask of the API in the public demo. Everything else is refused here, before
// it reaches the API. The API's own permission checks still apply to what passes.
const ID = "[0-9a-fA-F-]{36}";
const WRITE_ALLOW = [
  ["POST", /^\/v1\/auth\/refresh$/],
  ["POST", /^\/v1\/auth\/logout$/],
  ["POST", /^\/v1\/conversations$/],
  ["POST", new RegExp(`^/v1/conversations/${ID}/messages$`)],
  ["PATCH", new RegExp(`^/v1/conversations/${ID}$`)],
  ["DELETE", new RegExp(`^/v1/conversations/${ID}$`)],
  ["POST", /^\/v1\/rag\/query$/],
];
const READ_DENY = [/^\/v1\/members(\/|$)/, /^\/v1\/invitations(\/|$)/];
const API_PREFIXES = ["/v1/", "/.well-known/"];

const DEFAULT_FORWARD_HEADERS = ["cf-connecting-ip", "user-agent", "x-request-id"];

export function createWorker(adapter = {}) {
  const clientAddress = adapter.clientAddress ?? defaultClientAddress;
  const forwardHeaderNames = adapter.forwardHeaders ?? DEFAULT_FORWARD_HEADERS;
  const resolveUrl = adapter.resolveUrl ?? ((request) => new URL(request.url));
  const loadAsset = adapter.loadAsset ?? null;
  const loadShell = adapter.loadShell ?? null;

  // Per isolate / module: the demo host's access token and the last readiness answer. Both are
  // caches; losing them costs one extra request.
  const cache = { hostToken: null, hostTokenExpires: 0, readyz: null, readyzAt: 0 };

  return {
    async fetch(request, env) {
      try {
        return await route(request, env);
      } catch (error) {
        // Never let an exception produce a platform error page without the security headers.
        console.error("worker_error", error && error.name);
        return problem(500, "The demo site could not handle this request.", requestId(request));
      }
    },
  };

  async function route(request, env) {
    const url = resolveUrl(request);
    if (url === null) return notFound();
    const path = url.pathname;
    const method = request.method.toUpperCase();

    if (path === "/_web/healthz") {
      return withHeaders(json(200, { status: "ok", service: "web" }), CSP_API, {
        "Cache-Control": "no-store",
      });
    }
    if (path === SESSION_PATH) return startVisitorSession(request, env, url);
    if (path === ENTRY_PATH) return entryPage(method, env, 200, null);
    if (path === "/readyz" || API_PREFIXES.some((prefix) => path.startsWith(prefix))) {
      return api(request, env, url, method);
    }
    return staticFile(request, env, url, method);
  }

  async function api(request, env, url, method) {
    const id = requestId(request);
    if (!configured(env)) {
      return problem(503, "The demo is not configured.", id, "demo_not_configured");
    }
    if (!allowed(method, url.pathname)) {
      return problem(403, "This action is switched off in the public demo.", id, "demo_read_only");
    }
    const length = Number(request.headers.get("content-length") || "0");
    if (!Number.isFinite(length) || length > MAX_API_BODY_BYTES) {
      return problem(413, "The request body is larger than this server accepts.", id);
    }

    if (url.pathname === "/readyz" && method === "GET") {
      const now = Date.now();
      if (cache.readyz && now - cache.readyzAt < READYZ_TTL_MS) return replay(cache.readyz);
      const fresh = await upstream(env, request, url, method, id, null);
      if (fresh.status === 200 || fresh.status === 503) {
        const body = await fresh.text();
        cache.readyz = { status: fresh.status, body, type: fresh.headers.get("content-type") };
        cache.readyzAt = now;
        return replay(cache.readyz);
      }
      return fresh;
    }

    const hasBody = method !== "GET" && method !== "HEAD";
    let body = null;
    if (hasBody) {
      // Read (not streamed): the length header can lie, and the limit is small.
      const bytes = await request.arrayBuffer();
      if (bytes.byteLength > MAX_API_BODY_BYTES) {
        return problem(413, "The request body is larger than this server accepts.", id);
      }
      body = bytes;
    }
    return upstream(env, request, url, method, id, body);
  }

  function upstreamHeaders(env, request, url, id, extra) {
    const headers = new Headers();
    for (const name of [
      "accept",
      "accept-language",
      "authorization",
      "content-type",
      "cookie",
      "origin",
      "sec-fetch-site",
      "user-agent",
      "x-csrf-token",
      "traceparent",
    ]) {
      const value = request.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    headers.set("X-Request-ID", id);
    headers.set("X-Forwarded-For", clientAddress(request));
    headers.set("X-Forwarded-Proto", "https");
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Nexus-Edge-Key", env.ORBYTE_EDGE_KEY);
    // The API takes the visitor's address from this header, and only from the holder of the key:
    // whatever its own host does to X-Forwarded-For on the way no longer matters.
    headers.set("X-Nexus-Edge-Client", clientAddress(request));
    for (const [name, value] of Object.entries(extra || {})) headers.set(name, value);
    return headers;
  }

  async function call(env, path, init, clientSignal) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), UPSTREAM_TIMEOUT_MS);
    const onAbort = () => controller.abort();
    if (clientSignal) {
      if (clientSignal.aborted) controller.abort();
      else clientSignal.addEventListener("abort", onAbort, { once: true });
    }
    try {
      return await fetch(apiOrigin(env) + path, {
        ...init,
        redirect: "manual",
        signal: controller.signal,
      });
    } finally {
      clearTimeout(timer);
      if (clientSignal) clientSignal.removeEventListener("abort", onAbort);
    }
  }

  async function upstream(env, request, url, method, id, body) {
    let response;
    try {
      response = await call(
        env,
        url.pathname + url.search,
        {
          method,
          headers: upstreamHeaders(env, request, url, id),
          body,
        },
        request.signal,
      );
    } catch (error) {
      return error && error.name === "AbortError"
        ? problem(504, "The Orbyte API did not answer in time.", id)
        : problem(502, "The Orbyte API is not reachable.", id);
    }
    // An error page of the API's host (it is asleep, restarting or over its quota) is not an API
    // answer: replace it, as the web container does. The API's own errors pass through.
    const type = (response.headers.get("content-type") || "").toLowerCase();
    const fromApi = type.includes("json") || type.includes("text/event-stream");
    if (response.status >= 500 && !fromApi) {
      return response.status === 504
        ? problem(504, "The Orbyte API did not answer in time.", id)
        : problem(502, "The Orbyte API is not reachable.", id);
    }
    if (response.status >= 300 && response.status < 400) {
      return problem(502, "The Orbyte API is not reachable.", id); // the API never redirects
    }

    const headers = new Headers();
    for (const name of [
      "content-type",
      "cache-control",
      "retry-after",
      "www-authenticate",
      "x-request-id",
      "traceparent",
      "x-accel-buffering",
      "etag",
      "last-modified",
      "content-disposition",
    ]) {
      const value = response.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    for (const cookie of setCookies(response.headers)) headers.append("Set-Cookie", cookie);
    if (!headers.has("cache-control")) headers.set("Cache-Control", "no-store");
    if (!headers.has("x-request-id")) headers.set("X-Request-ID", id);
    return withHeaders(
      new Response(response.body, { status: response.status, headers }),
      CSP_API,
      {},
    );
  }

  async function startVisitorSession(request, env, url) {
    const method = request.method.toUpperCase();
    if (method !== "POST") {
      return withHeaders(
        new Response(null, { status: 405, headers: { Allow: "POST" } }),
        CSP_API,
        { "Cache-Control": "no-store" },
      );
    }
    if (!configured(env)) return entryPage("GET", env, 503, "The demo is not configured yet.");
    // Only this site's own page may start a session: a form on another site must not be able
    // to plant a session in a visitor's browser.
    const origin = request.headers.get("origin");
    const site = request.headers.get("sec-fetch-site");
    const sameOrigin = origin === url.origin && (site === null || site === "same-origin");
    if (!sameOrigin) {
      return entryPage("GET", env, 403, "Start the demo with the button on this page.");
    }

    const id = requestId(request);
    let accepted;
    try {
      accepted = await createVisitor(env, request, url, id);
    } catch (error) {
      console.error("visitor_session_failed", error && error.name);
      return entryPage("GET", env, 503, UNAVAILABLE);
    }
    if (accepted.status === 429) {
      return entryPage(
        "GET",
        env,
        429,
        "Too many demo sessions were started from your network. Try again in a few minutes.",
        accepted.headers.get("retry-after"),
      );
    }
    if (accepted.status !== 200) {
      console.error("visitor_session_refused", accepted.status);
      return entryPage("GET", env, 503, UNAVAILABLE);
    }

    // The app starts a session by itself from these two cookies (it refreshes on load); the
    // access token in the body is not needed and is not sent to the browser.
    // Fail closed: the session is handed to the browser only if the API says it is what the demo
    // promises, a viewer of the demo workspace and of nothing else. Anything else (a changed
    // role model, a wrong workspace, an unreadable answer) ends here, and no cookie is passed on.
    if (!(await isDemoViewer(accepted, env))) {
      console.error("visitor_session_not_viewer");
      return entryPage("GET", env, 503, UNAVAILABLE);
    }

    const headers = new Headers({
      Location: `/w/${env.ORBYTE_DEMO_TENANT_SLUG}/ask`,
      "Cache-Control": "no-store",
    });
    const cookies = setCookies(accepted.headers);
    if (cookies.length < 2) return entryPage("GET", env, 503, UNAVAILABLE);
    for (const cookie of cookies) headers.append("Set-Cookie", cookie);
    return withHeaders(new Response(null, { status: 303, headers }), CSP_API, {});
  }

  async function hostToken(env, request, url, id, forceNew) {
    if (!forceNew && cache.hostToken && Date.now() < cache.hostTokenExpires) return cache.hostToken;
    const response = await call(env, "/v1/auth/login", {
      method: "POST",
      headers: upstreamHeaders(env, new Request(url, { headers: forwardOnly(request) }), url, id, {
        "Content-Type": "application/json",
        Accept: "application/json",
      }),
      body: JSON.stringify({
        email: env.ORBYTE_DEMO_HOST_EMAIL,
        password: env.ORBYTE_DEMO_HOST_PASSWORD,
        tenant_slug: env.ORBYTE_DEMO_TENANT_SLUG,
      }),
    });
    if (response.status !== 200) throw new NamedError("HostLoginFailed");
    const grant = await response.json();
    cache.hostToken = grant.access_token;
    // Renew a minute early; never keep a token longer than the API says it lives.
    cache.hostTokenExpires = Date.now() + Math.max(0, Number(grant.expires_in) - 60) * 1000;
    return cache.hostToken;
  }

  async function createVisitor(env, request, url, id) {
    const base = new Request(url, { headers: forwardOnly(request) });
    const email = `visitor-${randomHex(12)}@${env.ORBYTE_DEMO_GUEST_EMAIL_DOMAIN}`;
    let invitation;
    for (const forceNew of [false, true]) {
      const token = await hostToken(env, request, url, id, forceNew);
      invitation = await call(env, "/v1/invitations", {
        method: "POST",
        headers: upstreamHeaders(env, base, url, id, {
          "Content-Type": "application/json",
          Accept: "application/json",
          Authorization: `Bearer ${token}`,
        }),
        body: JSON.stringify({ email, role: "viewer" }),
      });
      if (invitation.status !== 401) break; // 401: the cached token was revoked; sign in once more
    }
    if (invitation.status !== 201) throw new NamedError("InvitationFailed");
    const created = await invitation.json();
    // A password nobody knows: generated here, used once, never stored or shown.
    return call(env, "/v1/invitations/accept", {
      method: "POST",
      headers: upstreamHeaders(env, base, url, id, {
        "Content-Type": "application/json",
        Accept: "application/json",
        Origin: url.origin,
      }),
      body: JSON.stringify({
        token: created.token,
        password: `${randomHex(24)}-Aa1!`,
        full_name: "Demo visitor",
      }),
    });
  }

  // Only what identifies the visitor to the API; never the visitor's own cookies or credentials.
  function forwardOnly(request) {
    const headers = new Headers();
    for (const name of forwardHeaderNames) {
      const value = request.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    return headers;
  }

  async function staticFile(request, env, url, method) {
    if (method !== "GET" && method !== "HEAD") {
      return withHeaders(
        new Response(null, { status: 405, headers: { Allow: "GET, HEAD" } }),
        CSP_APP,
        { "Cache-Control": "no-store" },
      );
    }
    const path = url.pathname;
    if (/\/\./.test(path)) return notFound(); // never serve dotfiles
    const named = /\.[a-z0-9]{1,8}$/i.test(path) && path !== "/index.html";

    if (named) {
      if (loadAsset) {
        const asset = await loadAsset(env, url, path, method);
        if (!asset) return notFound();
        const cacheControl = path.startsWith("/assets/")
          ? "public, max-age=31536000, immutable"
          : "no-cache";
        return withHeaders(asset, CSP_APP, { "Cache-Control": cacheControl });
      }
      // A path that names a file: serve it or answer 404, never the app's HTML. (Pages answers an
      // unknown path with index.html; that is recognised by its type.)
      const asset = await env.ASSETS.fetch(new Request(new URL(path, url), { method }));
      const type = (asset.headers.get("content-type") || "").toLowerCase();
      const isHtml = type.includes("text/html") && !/\.html?$/i.test(path);
      if (asset.status !== 200 || isHtml) return notFound();
      const cacheControl = path.startsWith("/assets/")
        ? "public, max-age=31536000, immutable"
        : "no-cache";
      return withHeaders(asset, CSP_APP, { "Cache-Control": cacheControl });
    }

    // Every other path is an application route: the app's HTML, with a fresh style nonce.
    let html;
    if (loadShell) {
      html = await loadShell(env, url, request);
      if (html === null) return notFound();
    } else {
      const shell = await env.ASSETS.fetch(new Request(new URL("/", url), { method: "GET" }));
      if (shell.status !== 200) return notFound();
      html = await shell.text();
    }
    const nonce = randomHex(16);
    if (!html.includes(NONCE_PLACEHOLDER)) {
      // A build without the placeholder would run with a nonce the page does not know: the
      // dialog's scroll lock would be blocked silently. Refuse rather than serve it.
      return problem(500, "The demo site is built incorrectly.", requestId(request));
    }
    html = html.replace(NONCE_PLACEHOLDER, nonce).replace("</head>", `  ${DEMO_META}\n  </head>`);
    const headers = new Headers({
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-cache",
    });
    return withHeaders(
      new Response(method === "HEAD" ? null : html, { status: 200, headers }),
      cspHtml(nonce),
      {},
    );
  }
}

export default createWorker();

// ------------------------------------------------------------------------------------- API

function allowed(method, path) {
  if (method === "GET" || method === "HEAD") return !READ_DENY.some((rule) => rule.test(path));
  return WRITE_ALLOW.some(([verb, rule]) => verb === method && rule.test(path));
}

function replay(saved) {
  const response = new Response(saved.body, {
    status: saved.status,
    headers: { "Content-Type": saved.type || "application/json" },
  });
  return withHeaders(response, CSP_API, { "Cache-Control": "no-store" });
}

const UNAVAILABLE =
  "The demo could not be started. Its server sleeps when nobody is visiting and takes about a minute to wake up: try again shortly.";

async function isDemoViewer(accepted, env) {
  let session;
  try {
    session = await accepted.json();
  } catch {
    return false;
  }
  const tenant = session && session.tenant;
  const tenants = session && session.tenants;
  return (
    tenant !== null &&
    typeof tenant === "object" &&
    tenant.role === "viewer" &&
    tenant.slug === env.ORBYTE_DEMO_TENANT_SLUG &&
    Array.isArray(tenants) &&
    tenants.length === 1 &&
    tenants[0].role === "viewer" &&
    tenants[0].slug === env.ORBYTE_DEMO_TENANT_SLUG
  );
}

function entryPage(method, env, status, message, retryAfter) {
  if (method !== "GET" && method !== "HEAD") {
    return withHeaders(
      new Response(null, { status: 405, headers: { Allow: "GET, HEAD" } }),
      CSP_API,
      { "Cache-Control": "no-store" },
    );
  }
  const notice = message ? `<p class="notice" role="alert">${escapeHtml(message)}</p>` : "";
  const body = `<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <meta name="referrer" content="same-origin" />
    <meta name="robots" content="noindex" />
    <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
    <link rel="stylesheet" href="/try-demo.css" />
    <title>Orbyte: read-only public demo</title>
  </head>
  <body>
    <main>
      <h1>Orbyte read-only demo</h1>
      <p class="lead">Ask questions about a small set of public sample documents and read the passages Orbyte retrieves for them, each with its citation.</p>
      ${notice}
      <form method="post" action="${SESSION_PATH}">
        <button type="submit">Start the demo</button>
      </form>
      <h2>What this demo is</h2>
      <ul>
        <li>You get your own temporary visitor account with the viewer role. No sign-up, no e-mail address, no password.</li>
        <li>The workspace holds public sample documents only. You can read them and ask about them.</li>
        <li>Uploading documents, agents, tool calls, approvals and evaluations are switched off here. The approvals walkthrough on the home page is a labelled recording.</li>
        <li>This demo is retrieval-only. A question returns the relevant passages from the sample documents with their citations and trust labels. No answer is generated, because no inference model is configured: the page shows "Answer not generated — no inference model configured".</li>
        <li>The passages are excerpts from the documents, not AI-generated text. Your question and the passages are not sent to any model provider.</li>
        <li>The server sleeps when nobody is visiting. The first request can take about a minute.</li>
        <li>Your questions are stored with your temporary account and are not shown to other visitors. Do not enter personal or confidential information.</li>
      </ul>
      <p><a href="/">Back to the home page</a></p>
    </main>
  </body>
</html>
`;
  const headers = new Headers({
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
  });
  if (retryAfter) headers.set("Retry-After", retryAfter);
  return withHeaders(new Response(method === "HEAD" ? null : body, { status, headers }), CSP_APP, {});
}

function notFound() {
  return withHeaders(
    new Response("Not found\n", {
      status: 404,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    }),
    CSP_APP,
    { "Cache-Control": "no-store" },
  );
}

// --------------------------------------------------------------------------------- helpers

class NamedError extends Error {
  constructor(name) {
    super(name);
    this.name = name;
  }
}

function configured(env) {
  const complete = [
    "ORBYTE_API_ORIGIN",
    "ORBYTE_EDGE_KEY",
    "ORBYTE_DEMO_TENANT_SLUG",
    "ORBYTE_DEMO_HOST_EMAIL",
    "ORBYTE_DEMO_HOST_PASSWORD",
    "ORBYTE_DEMO_GUEST_EMAIL_DOMAIN",
  ].every((name) => typeof env[name] === "string" && env[name].length > 0);
  if (!complete) return false;
  // The API is reached over HTTPS only; plain HTTP is accepted for this machine (rehearsals).
  try {
    const origin = new URL(env.ORBYTE_API_ORIGIN);
    const local = origin.hostname === "127.0.0.1" || origin.hostname === "localhost";
    return origin.protocol === "https:" || (origin.protocol === "http:" && local);
  } catch {
    return false;
  }
}

function apiOrigin(env) {
  return new URL(env.ORBYTE_API_ORIGIN).origin;
}

// The visitor's address as the platform reports it. A client cannot set CF-Connecting-IP on
// Cloudflare; the local server sets it from the socket and drops any value a client sent.
function defaultClientAddress(request) {
  const value = request.headers.get("cf-connecting-ip") || "";
  return /^[0-9a-fA-F:.]{3,45}$/.test(value) ? value : "0.0.0.0";
}

function requestId(request) {
  const incoming = request.headers.get("x-request-id") || "";
  return /^[A-Za-z0-9._-]{1,128}$/.test(incoming) ? incoming : randomHex(16);
}

function randomHex(bytes) {
  const buffer = new Uint8Array(bytes);
  crypto.getRandomValues(buffer);
  return Array.from(buffer, (b) => b.toString(16).padStart(2, "0")).join("");
}

function setCookies(headers) {
  if (typeof headers.getSetCookie === "function") return headers.getSetCookie();
  const single = headers.get("set-cookie"); // older runtimes; never splits on commas
  return single ? [single] : [];
}

function escapeHtml(text) {
  return String(text).replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
}

function json(status, value) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

// Errors produced here, in the API's problem+json format so the app shows its normal error state.
function problem(status, detail, id, code) {
  const titles = {
    403: "Forbidden",
    413: "Content Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
  };
  const body = { type: "about:blank", title: titles[status], status, detail };
  if (code) body.code = code;
  body.request_id = id;
  const response = new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/problem+json", "X-Request-ID": id },
  });
  return withHeaders(response, CSP_API, { "Cache-Control": "no-store" });
}

// The security headers of every response, set last so nothing upstream can override them.
function withHeaders(response, csp, extra) {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(COMMON_HEADERS)) headers.set(name, value);
  headers.set("Content-Security-Policy", csp);
  for (const [name, value] of Object.entries(extra)) headers.set(name, value);
  headers.delete("Access-Control-Allow-Origin");
  headers.delete("Server");
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}
