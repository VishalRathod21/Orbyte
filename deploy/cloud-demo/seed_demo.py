"""Prepare the public demo's workspace: owner, demo host, sample documents, inference opt-in.

    python deploy/cloud-demo/seed_demo.py [--signup] [--external-inference on|off|keep]

Run it from a laptop, against the API directly (not through the public site, which refuses
everything this script does). It is safe to run again: what already exists is left alone.

Before it can ingest anything, the two workers that process uploads must be running against the
same services, once, from any machine (deploy/cloud-demo/README.md, "Seeding"). The API host
of the demo runs no workers.

Settings come from the environment, never from the command line:

  ORBYTE_SEED_API_URL          the API's own address, for example https://<name>.onrender.com
  ORBYTE_EDGE_KEY              the value of NEXUS_EDGE_KEY on the API
  ORBYTE_DEMO_TENANT_SLUG      for example larkspur-demo
  ORBYTE_DEMO_TENANT_NAME      optional; default "Larkspur depot (public demo)"
  ORBYTE_SEED_OWNER_EMAIL      the workspace owner (use a role address: members can see it)
  ORBYTE_SEED_OWNER_PASSWORD   16 characters or more
  ORBYTE_DEMO_HOST_EMAIL       the account the public site uses to invite visitors (role admin)
  ORBYTE_DEMO_HOST_PASSWORD    16 characters or more; also stored as a secret of the site

Nothing secret is printed. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SAMPLES = Path(__file__).resolve().parent / "samples"
CHECK_QUESTION = "When does the Larkspur depot open on Saturdays?"
INGEST_TIMEOUT_SECONDS = 900


class SeedError(Exception):
    pass


class Api:
    def __init__(self, base: str, edge_key: str) -> None:
        parts = urllib.parse.urlsplit(base)
        local = parts.hostname in {"127.0.0.1", "localhost"}
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise SeedError("ORBYTE_SEED_API_URL must be https (http only for this machine)")
        self.base = base.rstrip("/")
        self.edge_key = edge_key
        self.token: str | None = None

    def call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        raw: bytes | None = None,
        content_type: str = "application/json",
        ok: tuple[int, ...] = (200,),
        auth: bool = True,
    ) -> tuple[int, Any]:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        request = urllib.request.Request(self.base + path, data=data, method=method)  # noqa: S310
        request.add_header("X-Nexus-Edge-Key", self.edge_key)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", content_type)
        if auth and self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310
                status, text = response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read().decode("utf-8", "replace")
        except urllib.error.URLError as exc:
            raise SeedError(f"{method} {path}: the API is not reachable ({exc.reason})") from None
        try:
            parsed = json.loads(text) if text else None
        except json.JSONDecodeError:
            parsed = None
        if status not in ok:
            detail = (parsed or {}).get("detail") if isinstance(parsed, dict) else None
            code = (parsed or {}).get("code") if isinstance(parsed, dict) else None
            raise SeedError(f"{method} {path}: HTTP {status} {code or ''} {detail or ''}".rstrip())
        return status, parsed


def setting(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise SeedError(f"{name} is not set")
    return value


def secret(name: str) -> str:
    value = setting(name)
    if len(value) < 16:
        raise SeedError(f"{name} must be at least 16 characters")
    return value


def sign_in_owner(api: Api, *, signup: bool) -> None:
    email, password = setting("ORBYTE_SEED_OWNER_EMAIL"), secret("ORBYTE_SEED_OWNER_PASSWORD")
    slug = setting("ORBYTE_DEMO_TENANT_SLUG")
    credentials = {"email": email, "password": password, "tenant_slug": slug}
    status, grant = api.call("POST", "/v1/auth/login", body=credentials, ok=(200, 401), auth=False)
    if status == 401:
        if not signup:
            raise SeedError(
                "the owner cannot sign in; pass --signup to create the workspace "
                "(the API then needs NEXUS_SIGNUP_ENABLED=true, temporarily)"
            )
        _, grant = api.call(
            "POST",
            "/v1/auth/signup",
            ok=(201,),
            auth=False,
            body={
                "email": email,
                "password": password,
                "full_name": "Demo owner",
                "organization_name": setting(
                    "ORBYTE_DEMO_TENANT_NAME", "Larkspur depot (public demo)"
                ),
                "organization_slug": slug,
            },
        )
        print(f"created workspace {slug} and its owner")
    else:
        print(f"signed in as the owner of {slug}")
    api.token = grant["access_token"]
    if grant["tenant"]["role"] != "owner":
        raise SeedError("ORBYTE_SEED_OWNER_EMAIL is not an owner of this workspace")


def ensure_host(api: Api) -> None:
    email, password = setting("ORBYTE_DEMO_HOST_EMAIL"), secret("ORBYTE_DEMO_HOST_PASSWORD")
    slug = setting("ORBYTE_DEMO_TENANT_SLUG")
    credentials = {"email": email, "password": password, "tenant_slug": slug}
    status, grant = api.call("POST", "/v1/auth/login", body=credentials, ok=(200, 401), auth=False)
    if status == 200:
        role = grant["tenant"]["role"]
        if role != "admin":
            raise SeedError(f"the demo host exists with role {role}; it must be admin")
        print("the demo host account exists (admin)")
        return
    _, created = api.call(
        "POST", "/v1/invitations", body={"email": email, "role": "admin"}, ok=(201,)
    )
    api.call(
        "POST",
        "/v1/invitations/accept",
        ok=(200,),
        auth=False,
        body={"token": created["token"], "password": password, "full_name": "Demo host"},
    )
    print("created the demo host account (admin)")


def documents(api: Api) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        query = "?limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        _, page = api.call("GET", "/v1/documents" + query)
        items += page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            return items


def upload_samples(api: Api) -> None:
    existing = {d["filename"] for d in documents(api)}
    files = sorted(p for p in SAMPLES.glob("*.md") if p.name != "README.md")
    if not files:
        raise SeedError(f"no sample documents in {SAMPLES}")
    for path in files:
        if path.name in existing:
            print(f"  {path.name}: already uploaded")
            continue
        api.call(
            "POST",
            "/v1/documents?filename=" + urllib.parse.quote(path.name),
            raw=path.read_bytes(),
            content_type="text/markdown; charset=utf-8",
            ok=(201,),
        )
        print(f"  {path.name}: uploaded")

    wanted = {p.name for p in files}
    deadline = time.monotonic() + INGEST_TIMEOUT_SECONDS
    while True:
        states = {d["filename"]: d for d in documents(api) if d["filename"] in wanted}
        pending = [
            n
            for n, d in states.items()
            if (d.get("ingestion") or {}).get("status") not in {"ready", "failed"}
        ]
        if not pending:
            break
        if time.monotonic() > deadline:
            raise SeedError(
                f"still not ingested after {INGEST_TIMEOUT_SECONDS} s: "
                f"{', '.join(sorted(pending))}. Are the workers running?"
            )
        time.sleep(5)
    failed = []
    for name in sorted(states):
        ingestion = states[name].get("ingestion") or {}
        trust = (states[name].get("trust") or {}).get("level", "not screened")
        print(
            f"  {name}: {ingestion.get('status')}, {ingestion.get('chunk_count')} chunks, "
            f"trust {trust}"
        )
        if ingestion.get("status") != "ready":
            failed.append(name)
    if failed:
        raise SeedError(f"ingestion failed for: {', '.join(failed)}")


def set_external_inference(api: Api, wanted: str) -> None:
    _, tenant = api.call("GET", "/v1/tenant")
    current = dict(tenant.get("settings") or {})
    enabled = current.get("external_inference_enabled") is True
    if wanted == "keep" or (wanted == "on") == enabled:
        print(f"external inference: {'on' if enabled else 'off'} (unchanged)")
        return
    # PATCH replaces the whole settings object: send every existing setting back.
    current["external_inference_enabled"] = wanted == "on"
    api.call("PATCH", "/v1/tenant", body={"settings": current})
    print(f"external inference: now {wanted}")


def switch_off_agents_and_tools(api: Api) -> None:
    """Workspace policy (ADR-0048): no agent run and no tool call in this workspace, whoever asks.

    The public site refuses those calls and visitors are viewers; this is the third layer, in the
    workspace itself. The settings are read back, and the seed fails if they did not take."""
    off = ("agents_enabled", "tools_enabled")
    _, tenant = api.call("GET", "/v1/tenant")
    current = dict(tenant.get("settings") or {})
    if any(current.get(name) is not False for name in off):
        # PATCH replaces the whole settings object: send every existing setting back.
        current.update(dict.fromkeys(off, False))
        api.call("PATCH", "/v1/tenant", body={"settings": current})
        _, tenant = api.call("GET", "/v1/tenant")
    stored = tenant.get("settings") or {}
    still_on = [name for name in off if stored.get(name) is not False]
    if still_on:
        raise SeedError(f"could not switch off {', '.join(still_on)} in the demo workspace")
    print("agents and tools: switched off for the workspace")


def check_retrieval(api: Api) -> None:
    _, result = api.call(
        "POST", "/v1/rag/query", body={"question": CHECK_QUESTION, "mode": "retrieve"}
    )
    names = sorted({c.get("filename", "?") for c in result.get("citations", [])})
    if "depot-handbook.md" not in names:
        raise SeedError(f"the check question did not retrieve the handbook (got {names})")
    print(f"retrieval check passed: {len(result['citations'])} passages from {', '.join(names)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--signup", action="store_true", help="create the workspace if the owner cannot sign in"
    )
    parser.add_argument(
        "--external-inference",
        choices=("on", "off", "keep"),
        default="keep",
        help="opt the workspace in to (or out of) external model providers",
    )
    args = parser.parse_args()
    try:
        api = Api(setting("ORBYTE_SEED_API_URL"), secret("ORBYTE_EDGE_KEY"))
        sign_in_owner(api, signup=args.signup)
        ensure_host(api)
        print("sample documents:")
        upload_samples(api)
        switch_off_agents_and_tools(api)
        set_external_inference(api, args.external_inference)
        check_retrieval(api)
    except SeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("the demo workspace is ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
