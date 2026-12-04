"""Create ./.env from .env.example, replacing placeholders with freshly generated secrets.

Usage (from the repository root; `cryptography` comes from the backend environment):

    uv run --project backend python scripts/generate_env.py              # new .env
    uv run --project backend python scripts/generate_env.py --add-missing  # add new variables only

Placeholders:
    __GENERATE__          random URL-safe secret (letters, digits, '_'; safe in URLs and JSON)
    __GENERATE_JWT_KID__  key id of a newly generated Ed25519 JWT signing key
    __GENERATE_JWT_KEY__  that key's private half (base64 PKCS#8 PEM)

`--add-missing` keeps every existing value in .env (no secret is rotated) and appends only the
variables the template has gained since the file was created.
"""

from __future__ import annotations

import argparse
import base64
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER = "__GENERATE__"
JWT_KID_PLACEHOLDER = "__GENERATE_JWT_KID__"
JWT_KEY_PLACEHOLDER = "__GENERATE_JWT_KEY__"


def _secret(name: str) -> str:
    if name.endswith("_ACCESS_KEY"):
        return "nx" + secrets.token_hex(10)  # access-key style identifier
    length = 48 if "CSRF" in name else 24  # CSRF HMAC secret: comfortably above the 32-byte minimum
    # Replace '-' so a secret never starts with a dash (CLI flag confusion).
    return secrets.token_urlsafe(length).replace("-", "x")


def _jwt_keypair() -> tuple[str, str]:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
    except ImportError:
        sys.exit(
            "generating the JWT signing key needs `cryptography`; run:\n"
            "  uv run --project backend python scripts/generate_env.py"
        )
    pem = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return f"k-{secrets.token_hex(6)}", base64.b64encode(pem).decode("ascii")


def render(template: str) -> list[tuple[str | None, str]]:
    """Return (key, line) pairs with all placeholders filled in."""
    needs_jwt = JWT_KID_PLACEHOLDER in template or JWT_KEY_PLACEHOLDER in template
    kid, private_key = _jwt_keypair() if needs_jwt else ("", "")
    rendered: list[tuple[str | None, str]] = []
    for line in template.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key.lstrip().startswith("#"):
            rendered.append((None, line))
            continue
        name, value = key.strip(), value.strip()
        if value == PLACEHOLDER:
            line = f"{key}={_secret(name)}"
        elif value == JWT_KID_PLACEHOLDER:
            line = f"{key}={kid}"
        elif value == JWT_KEY_PLACEHOLDER:
            line = f"{key}={private_key}"
        rendered.append((name, line))
    return rendered


def _existing_keys(path: Path) -> set[str]:
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, _ = line.partition("=")
        if sep and not key.lstrip().startswith("#"):
            keys.add(key.strip())
    return keys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="overwrite an existing .env")
    mode.add_argument(
        "--add-missing",
        action="store_true",
        help="append only variables missing from an existing .env (keeps current secrets)",
    )
    parser.add_argument("--output", default=str(ROOT / ".env"))
    args = parser.parse_args()

    out = Path(args.output)
    rendered = render((ROOT / ".env.example").read_text(encoding="utf-8"))

    if args.add_missing:
        if not out.exists():
            print(f"{out} does not exist; run without --add-missing first", file=sys.stderr)
            return 1
        present = _existing_keys(out)
        missing = [(k, line) for k, line in rendered if k is not None and k not in present]
        kid_missing = any(k == "NEXUS_JWT_KEY_ID" for k, _ in missing)
        key_missing = any(k == "NEXUS_JWT_SIGNING_KEY" for k, _ in missing)
        if kid_missing != key_missing:
            print(
                "NEXUS_JWT_KEY_ID and NEXUS_JWT_SIGNING_KEY must be added together", file=sys.stderr
            )
            return 1
        if missing:
            with out.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write("\n# ---- added by generate_env.py --add-missing\n")
                fh.writelines(f"{line}\n" for _, line in missing)
        names = ", ".join(k for k, _ in missing if k) or "nothing"
        print(f"added to {out}: {names}")
        return 0

    if out.exists() and not args.force:
        print(f"{out} already exists; use --force or --add-missing", file=sys.stderr)
        return 1
    with out.open("w", encoding="utf-8", newline="\n") as fh:  # LF on every platform
        fh.write("\n".join(line for _, line in rendered) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
