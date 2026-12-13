"""Check the settings of the public demo before they are entered at any provider.

    python deploy/cloud-demo/preflight.py --api-env API_FILE --pages-env PAGES_FILE [--seeding]

Both files are plain ``NAME=value`` lists that you keep outside the repository
(api.env.example and pages.env.example show the names). Nothing is sent anywhere and no value
is ever printed: every line of output names settings only.

The check fails closed. A setting this file does not know is a failure, because nobody has
reviewed what it does to a read-only public demo.

The demo is retrieval-only, and this check enforces it: any setting whose name looks like
inference configuration (a model, a route, a provider key) is refused, on the API and on the
site. No free provider serves the one approved model (SETUP.md, section 2), so the demo returns
retrieved passages with citations and generates no answer, until the owner approves a route and
this file is changed with it.

``--seeding`` accepts NEXUS_SIGNUP_ENABLED=true, which is needed only while seed_demo.py creates
the workspace. Run the check again without it before the site is published.

Exit status: 0 when every rule holds, 1 otherwise. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

MIN_KEY_BYTES = 32
MIN_PASSWORD_CHARS = 16

# Fixed values: the demo is only what was rehearsed with exactly these.
API_FIXED = {
    "NEXUS_ENV": {"production"},
    "NEXUS_LOG_FORMAT": {"json"},
    "NEXUS_AUTH_COOKIE_SECURE": {"true"},
    "NEXUS_QDRANT_ACCESS": {"read_only"},
    "NEXUS_EMBEDDING_THREADS": {"1"},
    "AWS_REQUEST_CHECKSUM_CALCULATION": {"when_required"},
    "AWS_RESPONSE_CHECKSUM_VALIDATION": {"when_required"},
}
API_REQUIRED = [
    *API_FIXED,
    "NEXUS_SIGNUP_ENABLED",
    "NEXUS_AUTH_ALLOWED_ORIGINS",
    "NEXUS_EDGE_KEY",
    "NEXUS_DATABASE_URL",
    "NEXUS_REDIS_URL",
    "NEXUS_CELERY_RESULT_BACKEND",
    "NEXUS_CELERY_BROKER_URL",
    "NEXUS_S3_ENDPOINT_URL",
    "NEXUS_S3_BUCKET",
    "NEXUS_S3_REGION",
    "NEXUS_S3_ACCESS_KEY_ID",
    "NEXUS_S3_SECRET_ACCESS_KEY",
    "NEXUS_QDRANT_URL",
    "NEXUS_QDRANT_API_KEY",
    "NEXUS_CSRF_SECRET",
    "NEXUS_JWT_KEY_ID",
    "NEXUS_JWT_SIGNING_KEY",
]
API_OPTIONAL = ["NEXUS_LOG_LEVEL"]
# Retrieval-only: any name that looks like inference configuration is refused, on the API and on
# the site, whether or not Orbyte would read it. (NEXUS_EMBEDDING_THREADS is retrieval, not
# inference: the embedding model is built into the image and runs locally.)
INFERENCE_NAME = re.compile(
    r"LLM|MODEL|RAG_|JUDGE|INFERENCE|GROQ|GEMINI|OPENAI|ANTHROPIC|MISTRAL|COHERE|OLLAMA|"
    r"OPENROUTER|TOGETHER|HUGGINGFACE|HF_TOKEN|WORKERS_AI",
)
RETRIEVAL_ONLY = "retrieval-only: no inference provider or model may be configured"
# Named so that the message can say why. Every other unknown name is refused as well.
API_FORBIDDEN = {
    "NEXUS_MCP_SERVERS_FILE": "tool servers",
    "NEXUS_DATABASE_MIGRATION_URL": "the schema owner's credentials on a public host",
    "NEXUS_PURGE_DATABASE_URL": "the purge role's credentials on a public host",
    "NEXUS_EMBEDDING_PROVIDER": "the image sets it; the fake provider must never be chosen",
    "PGSSLROOTCERT": "the image sets it to the public certificate authorities; do not override",
    "PGSSLMODE": "TLS for the database is set in NEXUS_DATABASE_URL only",
    "SSL_CERT_FILE": "the image's public certificate authorities must not be replaced",
    "SSL_CERT_DIR": "the image's public certificate authorities must not be replaced",
    "AWS_CA_BUNDLE": "the image's public certificate authorities must not be replaced",
    "REQUESTS_CA_BUNDLE": "the image's public certificate authorities must not be replaced",
    "PYTHONHTTPSVERIFY": "certificate verification must not be switched off",
}
PAGES_REQUIRED = [
    "ORBYTE_API_ORIGIN",
    "ORBYTE_DEMO_TENANT_SLUG",
    "ORBYTE_DEMO_GUEST_EMAIL_DOMAIN",
    "ORBYTE_DEMO_HOST_EMAIL",
    "ORBYTE_DEMO_HOST_PASSWORD",
    "ORBYTE_EDGE_KEY",
]
# Domains where a visitor address could belong to a real person.
MAILBOX_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
    "icloud.com", "me.com", "proton.me", "protonmail.com", "aol.com", "gmx.com", "zoho.com",
}  # fmt: skip
PLACEHOLDER = re.compile(r"change-me|placeholder|<|>|\.\.\.|your-|xxxx", re.IGNORECASE)
DOMAIN = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}")


class Report:
    def __init__(self) -> None:
        self.failures = 0
        self.lines: list[str] = []

    def check(self, rule: str, ok: bool, why: str = "") -> bool:
        if ok:
            self.lines.append(f"ok    {rule}")
        else:
            self.failures += 1
            self.lines.append(f"FAIL  {rule}" + (f": {why}" if why else ""))
        return ok


def read_env(path: Path, report: Report, label: str) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        report.check(f"{label}: the file can be read", False, "cannot open it")
        return values
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            report.check(f"{label}: line {number} is NAME=value", False)
            continue
        if name in values:
            report.check(f"{label}: {name} is set once", False, "set more than once")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    return values


def _url(value: str) -> tuple[str, str, str, str, dict[str, list[str]], bool]:
    """scheme, user, host, path, query, has a password. Never raises."""
    try:
        parts = urlsplit(value)
        return (
            parts.scheme,
            parts.username or "",
            parts.hostname or "",
            parts.path,
            parse_qs(parts.query),
            bool(parts.password),
        )
    except ValueError:
        return "", "", "", "", {}, False


def _site_origin(value: str) -> str | None:
    """The single https origin of the site, or None when the value is not exactly that."""
    if "," in value or value.endswith("/"):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or not DOMAIN.fullmatch(host):
        return None
    if parts.path or parts.query or parts.fragment or parts.username:
        return None
    return f"https://{host}" + (f":{port}" if port else "")


def check_api(env: dict[str, str], report: Report, *, seeding: bool) -> None:
    known = set(API_REQUIRED) | set(API_OPTIONAL)
    inference = sorted(name for name in env if INFERENCE_NAME.search(name))
    for name in sorted(env):
        if name in inference:
            report.check(f"api: {name} is not set", False, RETRIEVAL_ONLY)
        elif name in API_FORBIDDEN:
            report.check(f"api: {name} is not set", False, API_FORBIDDEN[name])
        elif name not in known:
            report.check(f"api: {name} is a reviewed setting", False, "not reviewed for the demo")
    report.check("api: retrieval-only, no inference provider or model is configured", not inference)
    for name in API_REQUIRED:
        value = env.get(name, "")
        if not report.check(f"api: {name} is set", bool(value)):
            continue
        report.check(f"api: {name} is not a placeholder", not PLACEHOLDER.search(value))
    for name, allowed in API_FIXED.items():
        if name in env:
            report.check(f"api: {name} has the rehearsed value", env[name] in allowed)

    signup = env.get("NEXUS_SIGNUP_ENABLED", "")
    if seeding:
        report.check("api: NEXUS_SIGNUP_ENABLED is true or false", signup in {"true", "false"})
    else:
        report.check(
            "api: NEXUS_SIGNUP_ENABLED is false",
            signup == "false",
            "sign-up must be off once the workspace exists (--seeding allows true)",
        )
    if "NEXUS_LOG_LEVEL" in env:
        level_ok = env["NEXUS_LOG_LEVEL"] in {"INFO", "WARNING", "ERROR"}
        report.check("api: NEXUS_LOG_LEVEL is INFO, WARNING or ERROR (never DEBUG)", level_ok)

    origin = _site_origin(env.get("NEXUS_AUTH_ALLOWED_ORIGINS", ""))
    report.check(
        "api: NEXUS_AUTH_ALLOWED_ORIGINS is one https origin (no path, no slash, no list)",
        origin is not None,
    )
    for name in ("NEXUS_EDGE_KEY", "NEXUS_QDRANT_API_KEY", "NEXUS_CSRF_SECRET"):
        long_enough = len(env.get(name, "").encode()) >= MIN_KEY_BYTES
        report.check(f"api: {name} has at least {MIN_KEY_BYTES} bytes", long_enough)

    scheme, user, host, path, query, password = _url(env.get("NEXUS_DATABASE_URL", ""))
    report.check("api: NEXUS_DATABASE_URL uses postgresql+asyncpg", scheme == "postgresql+asyncpg")
    report.check(
        "api: NEXUS_DATABASE_URL signs in as nexus_app",
        user == "nexus_app" and password,
        "the runtime role only: never the account role, nexus_owner or nexus_purge",
    )
    # Exactly ssl=verify-full, once, and no other TLS parameter. `ssl` is the asyncpg driver's
    # name for it: libpq's `sslmode` is not read by this driver and would leave the connection
    # unverified. Anything weaker (require, verify-ca, prefer, allow, disable) is refused: require
    # encrypts without checking who the server is. The image's start script enforces the same.
    tls_parameters = sorted(name for name in query if name.startswith("ssl") or "tls" in name)
    report.check(
        "api: NEXUS_DATABASE_URL verifies the server (exactly ?ssl=verify-full, nothing weaker)",
        query.get("ssl", []) == ["verify-full"] and tls_parameters == ["ssl"],
        "the database's certificate and host name must be verified; ssl=require is not accepted",
    )
    report.check(
        "api: NEXUS_DATABASE_URL uses the direct endpoint, not a pooled one",
        bool(host) and "pooler" not in host,
        "transaction pooling drops the session settings that row-level security relies on",
    )
    report.check("api: NEXUS_DATABASE_URL names a database", len(path) > 1)

    for name in ("NEXUS_REDIS_URL", "NEXUS_CELERY_RESULT_BACKEND"):
        scheme, _, host, path, query, password = _url(env.get(name, ""))
        report.check(
            f"api: {name} uses rediss (TLS) with a password", scheme == "rediss" and password
        )
        report.check(
            f"api: {name} uses database 0",
            path in {"", "/", "/0"},
            "the free Redis has a single database",
        )
        if name == "NEXUS_CELERY_RESULT_BACKEND":
            report.check(
                f"api: {name} ends with ?ssl_cert_reqs=required",
                query.get("ssl_cert_reqs", [""])[0].lower() in {"required", "cert_required"},
                "without it the workers refuse to start, and the certificate must be verified",
            )
    scheme, _, host, _, _, password = _url(env.get("NEXUS_CELERY_BROKER_URL", ""))
    report.check(
        "api: NEXUS_CELERY_BROKER_URL uses amqps (TLS) with a password",
        scheme == "amqps" and bool(host) and password,
    )
    for name in ("NEXUS_S3_ENDPOINT_URL", "NEXUS_QDRANT_URL"):
        scheme, user, host, _, _, _ = _url(env.get(name, ""))
        https_only = scheme == "https" and bool(host) and not user
        report.check(f"api: {name} is https, with no credentials in it", https_only)

    secrets = [
        env.get(n, "") for n in ("NEXUS_EDGE_KEY", "NEXUS_CSRF_SECRET", "NEXUS_QDRANT_API_KEY")
    ]
    secrets = [s for s in secrets if s]
    report.check(
        "api: the edge key, CSRF secret and vector key all differ",
        len(set(secrets)) == len(secrets),
    )


def check_pages(env: dict[str, str], report: Report) -> None:
    inference = sorted(name for name in env if INFERENCE_NAME.search(name))
    for name in sorted(env):
        if name in inference:
            report.check(f"site: {name} is not set", False, RETRIEVAL_ONLY)
        elif name not in PAGES_REQUIRED:
            report.check(f"site: {name} is a reviewed setting", False, "not reviewed for the demo")
    report.check(
        "site: retrieval-only, no inference provider or model is configured", not inference
    )
    for name in PAGES_REQUIRED:
        value = env.get(name, "")
        if report.check(f"site: {name} is set", bool(value)):
            report.check(f"site: {name} is not a placeholder", not PLACEHOLDER.search(value))
    report.check(
        "site: ORBYTE_API_ORIGIN is one https origin (no path, no slash)",
        _site_origin(env.get("ORBYTE_API_ORIGIN", "")) is not None,
    )
    slug_ok = re.fullmatch(
        r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", env.get("ORBYTE_DEMO_TENANT_SLUG", "")
    )
    report.check("site: ORBYTE_DEMO_TENANT_SLUG is a workspace slug", bool(slug_ok))
    domain = env.get("ORBYTE_DEMO_GUEST_EMAIL_DOMAIN", "").lower()
    report.check(
        "site: ORBYTE_DEMO_GUEST_EMAIL_DOMAIN is a domain where no real mailbox can exist",
        bool(DOMAIN.fullmatch(domain)) and domain not in MAILBOX_DOMAINS,
        "use a domain you control (or a subdomain of one), never a public mail provider",
    )
    host_email = env.get("ORBYTE_DEMO_HOST_EMAIL", "")
    report.check(
        "site: ORBYTE_DEMO_HOST_EMAIL is an address",
        bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", host_email)),
    )
    report.check(
        f"site: ORBYTE_DEMO_HOST_PASSWORD has at least {MIN_PASSWORD_CHARS} characters",
        len(env.get("ORBYTE_DEMO_HOST_PASSWORD", "")) >= MIN_PASSWORD_CHARS,
    )
    edge_long = len(env.get("ORBYTE_EDGE_KEY", "").encode()) >= MIN_KEY_BYTES
    report.check(f"site: ORBYTE_EDGE_KEY has at least {MIN_KEY_BYTES} bytes", edge_long)


def check_together(api: dict[str, str], pages: dict[str, str], report: Report) -> None:
    edge = api.get("NEXUS_EDGE_KEY", "")
    report.check(
        "both: the site's ORBYTE_EDGE_KEY equals the API's NEXUS_EDGE_KEY",
        bool(edge) and edge == pages.get("ORBYTE_EDGE_KEY", ""),
    )
    site = _site_origin(api.get("NEXUS_AUTH_ALLOWED_ORIGINS", ""))
    api_origin = _site_origin(pages.get("ORBYTE_API_ORIGIN", ""))
    report.check(
        "both: the site and the API are different origins",
        site is not None and api_origin is not None and site != api_origin,
        "NEXUS_AUTH_ALLOWED_ORIGINS is the public site; ORBYTE_API_ORIGIN is the API host",
    )
    host_password = pages.get("ORBYTE_DEMO_HOST_PASSWORD", "")
    reused = host_password and host_password in api.values()
    report.check("both: the demo host's password is not reused as an API secret", not reused)


def run(api_file: Path, pages_file: Path, *, seeding: bool) -> Report:
    report = Report()
    api = read_env(api_file, report, "api")
    pages = read_env(pages_file, report, "site")
    check_api(api, report, seeding=seeding)
    check_pages(pages, report)
    check_together(api, pages, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--api-env", required=True, type=Path, help="the API's settings file")
    parser.add_argument(
        "--site-env",
        "--pages-env",
        dest="pages_env",
        required=True,
        type=Path,
        help="the site's settings file",
    )
    parser.add_argument("--seeding", action="store_true", help="accept sign-up switched on")
    args = parser.parse_args(argv)
    report = run(args.api_env, args.pages_env, seeding=args.seeding)
    print("\n".join(report.lines))
    if report.failures:
        print(f"\n{report.failures} rule(s) failed. Do not deploy with these settings.")
        return 1
    print(
        "\nevery rule holds" + (" (seeding: run again without --seeding)" if args.seeding else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
