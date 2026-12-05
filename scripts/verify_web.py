"""Check a running Nexus `web` server from the outside: routing, caching, security headers.

    python scripts/verify_web.py https://nexus.example.com [--cafile ca.crt] [--http-port 80]

Uses only the standard library and makes read-only requests with no credentials. It checks what
the server actually sends, not what the configuration says. Exit code 1 when any check fails.

What it can't check: anything that needs a signed-in user (cookies, sessions). The Playwright
suite covers those (frontend/tests/e2e/production.spec.ts).
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import re
import ssl
import sys
from dataclasses import dataclass, field
from urllib.parse import urlsplit

CSP_REQUIRED = {
    "default-src": "'self'",
    "script-src": "'self'",
    "style-src": "'self'",
    "connect-src": "'self'",
    "font-src": "'self'",
    "img-src": "'self'",
    "object-src": "'none'",
    "base-uri": "'self'",
    "form-action": "'self'",
    "frame-ancestors": "'none'",
}
CSP_FORBIDDEN = ("'unsafe-inline'", "'unsafe-eval'", "*", "http:", "https:", "data:", "blob:")


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    all_headers: list[tuple[str, str]] = field(default_factory=list)


class Checker:
    def __init__(self, base: str, cafile: str | None, http_port: int | None) -> None:
        parts = urlsplit(base)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise SystemExit("the URL must be http(s)://host[:port]")
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.http_port = http_port
        self.context = ssl.create_default_context(cafile=cafile) if self.scheme == "https" else None
        self.failures: list[str] = []
        self.passed = 0

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        plain_port: int | None = None,
        host_header: str | None = None,
    ) -> Response:
        if plain_port is not None:
            conn: http.client.HTTPConnection = http.client.HTTPConnection(
                self.host, plain_port, timeout=15
            )
        elif self.scheme == "https":
            conn = http.client.HTTPSConnection(
                self.host, self.port, timeout=15, context=self.context
            )
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=15)
        try:
            send = dict(headers or {})
            if host_header:
                send["Host"] = host_header
            conn.request(method, path, body=body, headers=send)
            raw = conn.getresponse()
            data = raw.read()
            pairs = [(k.lower(), v) for k, v in raw.getheaders()]
            return Response(raw.status, dict(pairs), data, pairs)
        finally:
            conn.close()

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        if ok:
            self.passed += 1
            print(f"  ok    {name}")
        else:
            self.failures.append(name)
            print(f"  FAIL  {name}{': ' + detail if detail else ''}")

    @staticmethod
    def app_shell(body: bytes) -> bytes:
        """The HTML document without its per-response nonce, for comparing two responses."""
        return re.sub(rb'nonce="[0-9a-f]{32}"', b'nonce=""', body)

    # ------------------------------------------------------------------ checks
    def security_headers(self, label: str, res: Response, *, app: bool, html: bool = False) -> None:
        h = res.headers
        self.check(
            f"{label}: X-Content-Type-Options nosniff", h.get("x-content-type-options") == "nosniff"
        )
        self.check(
            f"{label}: Referrer-Policy same-origin", h.get("referrer-policy") == "same-origin"
        )
        self.check(f"{label}: X-Frame-Options DENY", h.get("x-frame-options") == "DENY")
        self.check(
            f"{label}: Cross-Origin-Opener-Policy same-origin",
            h.get("cross-origin-opener-policy") == "same-origin",
        )
        policy = h.get("permissions-policy", "")
        self.check(
            f"{label}: Permissions-Policy denies camera, microphone, geolocation",
            all(f"{feature}=()" in policy for feature in ("camera", "microphone", "geolocation")),
            policy,
        )
        self.check(
            f"{label}: no Server version",
            not re.search(r"\d", h.get("server", "")),
            h.get("server", ""),
        )
        for name in (
            "content-security-policy",
            "x-content-type-options",
            "strict-transport-security",
        ):
            count = sum(1 for key, _ in res.all_headers if key == name)
            self.check(f"{label}: {name} sent at most once", count <= 1, f"{count} times")
        hsts = h.get("strict-transport-security")
        if self.scheme == "https":
            match = re.fullmatch(r"max-age=(\d+)", hsts or "")
            self.check(
                f"{label}: HSTS present over HTTPS",
                bool(match) and int(match.group(1)) > 0,
                str(hsts),
            )
        else:
            self.check(f"{label}: no HSTS over plain HTTP", hsts is None, str(hsts))
        csp = h.get("content-security-policy", "")
        directives = {
            part.split()[0]: " ".join(part.split()[1:]) for part in csp.split(";") if part.strip()
        }
        if app:
            for directive, value in CSP_REQUIRED.items():
                got = directives.get(directive, "")
                if html and directive == "style-src":
                    # The HTML document allows one extra thing: a per-response style nonce.
                    ok = bool(re.fullmatch(r"'self' 'nonce-[0-9a-f]{32}'", got))
                    self.check(f"{label}: CSP style-src 'self' plus a 32-hex nonce", ok, csp)
                else:
                    self.check(f"{label}: CSP {directive} {value}", got == value, csp)
            tokens = csp.replace(";", " ").split()
            self.check(
                f"{label}: CSP has no unsafe-inline, unsafe-eval, wildcard or scheme source",
                not any(token in CSP_FORBIDDEN for token in tokens),
                csp,
            )
        else:
            self.check(
                f"{label}: CSP default-src 'none'", directives.get("default-src") == "'none'", csp
            )

    def run(self) -> int:
        print(f"Checking {self.scheme}://{self.host}:{self.port}")

        index = self.request("GET", "/")
        self.check(
            "GET / is 200 HTML",
            index.status == 200 and index.headers.get("content-type", "").startswith("text/html"),
        )
        self.check(
            "index.html is revalidated (Cache-Control: no-cache)",
            index.headers.get("cache-control") == "no-cache",
        )
        self.security_headers("index.html", index, app=True, html=True)
        html = index.body.decode("utf-8", "replace")
        shell = self.app_shell(index.body)
        nonce_re = r"'nonce-([0-9a-f]{32})'"
        nonce = re.search(nonce_re, index.headers.get("content-security-policy", ""))
        meta = re.search(r'<meta property="csp-nonce" nonce="([^"]+)"', html)
        self.check(
            "index.html carries the same nonce as its CSP header",
            bool(nonce and meta and nonce.group(1) == meta.group(1)),
        )
        self.check(
            "index.html has no unreplaced nonce placeholder", "__NEXUS_CSP_NONCE__" not in html
        )
        again = self.request(
            "GET", "/", headers={"X-Request-ID": "feedfacefeedfacefeedfacefeedface"}
        )
        nonce2 = re.search(nonce_re, again.headers.get("content-security-policy", ""))
        self.check(
            "the nonce is new for every response",
            bool(nonce and nonce2 and nonce.group(1) != nonce2.group(1)),
        )
        self.check(
            "the nonce never comes from the caller's X-Request-ID",
            bool(nonce2) and nonce2.group(1) != "feedfacefeedfacefeedfacefeedface",
        )
        self.check(
            "index.html has no inline script or style",
            not re.search(r"<script(?![^>]*\bsrc=)|<style|\sstyle=", html),
        )
        self.check(
            "index.html names no local development host",
            not re.search(r"(localhost|127\.0\.0\.1):\d+", html),
        )

        for route in (
            "/login",
            "/w/acme/ask",
            "/w/acme/settings/members",
            "/w/acme/knowledge/0b0e7c1e-6a51-4c8e-9d0a-3f1c2b4d5e6f",
        ):
            res = self.request("GET", route)
            self.check(
                f"GET {route} serves the app (SPA fallback)",
                res.status == 200 and self.app_shell(res.body) == shell,
            )
            self.check(
                f"GET {route} is revalidated and carries the nonce CSP",
                res.headers.get("cache-control") == "no-cache"
                and bool(re.search(nonce_re, res.headers.get("content-security-policy", ""))),
            )

        scripts = re.findall(r'(?:src|href)="(/assets/[^"]+\.js)"', html)
        styles = re.findall(r'href="(/assets/[^"]+\.css)"', html)
        self.check(
            "index.html references hashed scripts and styles", bool(scripts) and bool(styles)
        )
        for path, kind in (
            ((scripts[0], "application/javascript"), (styles[0], "text/css"))
            if scripts and styles
            else ()
        ):
            res = self.request("GET", path, headers={"Accept-Encoding": "gzip"})
            self.check(
                f"{path} is 200 {kind}",
                res.status == 200 and res.headers.get("content-type", "").startswith(kind),
                res.headers.get("content-type", ""),
            )
            self.check(
                f"{path} is cached for a year, immutable",
                res.headers.get("cache-control") == "public, max-age=31536000, immutable",
                res.headers.get("cache-control", ""),
            )
            self.check(
                f"{path} is gzip-compressed",
                res.headers.get("content-encoding") == "gzip"
                and len(gzip.decompress(res.body)) > len(res.body),
            )
            self.security_headers(path, res, app=True)

        res = self.request("GET", "/theme-init.js")
        self.check(
            "/theme-init.js is served and revalidated",
            res.status == 200 and res.headers.get("cache-control") == "no-cache",
        )
        res = self.request("GET", "/favicon.svg")
        self.check(
            "/favicon.svg is image/svg+xml",
            res.status == 200 and res.headers.get("content-type", "").startswith("image/svg+xml"),
        )

        for path in ("/assets/missing-abc123.js", "/missing.png", "/assets/"):
            res = self.request("GET", path)
            self.check(
                f"GET {path} is 404, not the app",
                res.status in {403, 404} and self.app_shell(res.body) != shell,
                str(res.status),
            )
        for path in ("/.env", "/.git/config"):
            res = self.request("GET", path)
            self.check(
                f"GET {path} is 404",
                res.status == 404 and self.app_shell(res.body) != shell,
                str(res.status),
            )

        health = self.request("GET", "/_web/healthz")
        self.check(
            "/_web/healthz answers ok for the web server",
            health.status == 200 and json.loads(health.body) == {"status": "ok", "service": "web"},
        )
        self.check("/_web/healthz is not cached", health.headers.get("cache-control") == "no-store")
        ready = self.request("GET", "/readyz")
        try:
            ready_body = json.loads(ready.body)
        except ValueError:
            ready_body = {}
        self.check(
            "/readyz reaches the API (the app's status banner depends on it)",
            ready.status in {200, 503} and ready_body.get("status") in {"ready", "not_ready"},
            f"{ready.status} {ready.body[:80]!r}",
        )
        self.check(
            "/readyz is not stored by browsers",
            "no-store" in ready.headers.get("cache-control", ""),
        )
        res = self.request("GET", "/healthz")
        self.check("the API's /healthz is not exposed publicly", self.app_shell(res.body) == shell)

        me = self.request("GET", "/v1/me", headers={"X-Request-ID": "verify-web-0001"})
        self.check(
            "GET /v1/me reaches the API (401 problem+json)",
            me.status == 401
            and me.headers.get("content-type", "").startswith("application/problem+json"),
            f"{me.status} {me.headers.get('content-type')}",
        )
        self.check(
            "API response echoes the caller's X-Request-ID",
            me.headers.get("x-request-id") == "verify-web-0001",
            str(me.headers.get("x-request-id")),
        )
        self.check(
            "API responses are not stored (Cache-Control: no-store)",
            "no-store" in me.headers.get("cache-control", ""),
            str(me.headers.get("cache-control")),
        )
        self.check(
            "API responses are not compressed by the proxy", "content-encoding" not in me.headers
        )
        self.security_headers("/v1/me", me, app=False)

        res = self.request(
            "POST", "/v1/auth/login", headers={"Content-Type": "application/json"}, body=b"{}"
        )
        self.check(
            "POST passes through with the API's own validation error (422)",
            res.status == 422,
            str(res.status),
        )
        res = self.request("DELETE", "/v1/documents/0b0e7c1e-6a51-4c8e-9d0a-3f1c2b4d5e6f")
        self.check(
            "DELETE passes through with the API's status (401)", res.status == 401, str(res.status)
        )
        res = self.request("GET", "/v1/definitely-not-a-route")
        self.check(
            "unknown API path is the API's 404, not the app",
            res.status == 404 and self.app_shell(res.body) != shell,
            str(res.status),
        )
        res = self.request(
            "POST",
            "/v1/auth/login",
            headers={"Content-Type": "application/json"},
            body=b"x" * (2 * 1024 * 1024),
        )
        self.check(
            "oversized JSON body is refused with 413 problem+json",
            res.status == 413
            and res.headers.get("content-type", "").startswith("application/problem+json"),
            f"{res.status} {res.headers.get('content-type')}",
        )
        res = self.request("GET", "/.well-known/jwks.json")
        self.check(
            "/.well-known/jwks.json is proxied",
            res.status == 200 and "keys" in json.loads(res.body),
            str(res.status),
        )

        res = self.request("GET", "/", host_header="evil.example.net")
        self.check("an unknown Host header is refused (421)", res.status == 421, str(res.status))

        if self.scheme == "https" and self.http_port:
            res = self.request("GET", "/w/acme?x=1", plain_port=self.http_port)
            port = "" if self.port == 443 else f":{self.port}"
            want = f"https://{self.host}{port}/w/acme?x=1"
            self.check(
                "plain HTTP redirects to HTTPS (308) keeping the path",
                res.status == 308 and res.headers.get("location") == want,
                f"{res.status} {res.headers.get('location')}",
            )
            self.check(
                "the plain-HTTP redirect carries no HSTS",
                "strict-transport-security" not in res.headers,
            )

        print(f"\n{self.passed} checks passed, {len(self.failures)} failed")
        return 1 if self.failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="base URL of the site, for example https://nexus.example.com")
    parser.add_argument("--cafile", help="CA certificate to verify the site with (private CAs)")
    parser.add_argument("--http-port", type=int, help="plain-HTTP port, to check the redirect")
    args = parser.parse_args()
    return Checker(args.url.rstrip("/"), args.cafile, args.http_port).run()


if __name__ == "__main__":
    sys.exit(main())
