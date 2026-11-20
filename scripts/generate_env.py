"""Create ./.env from .env.example, replacing __GENERATE__ placeholders with random secrets.

Usage (from the repository root):  python scripts/generate_env.py [--force]

Secrets are URL-safe and JSON-safe (letters, digits, '-', '_'), so they can be embedded in
connection URLs and in the SeaweedFS identity config without escaping. Standard library only.
"""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER = "__GENERATE__"


def _secret(name: str) -> str:
    if name.endswith("_ACCESS_KEY"):
        return "nx" + secrets.token_hex(10)  # access-key style identifier
    # Replace '-' so a secret never starts with a dash (CLI flag confusion).
    return secrets.token_urlsafe(24).replace("-", "x")


def render(template: str) -> str:
    lines = []
    for line in template.splitlines():
        key, sep, value = line.partition("=")
        if sep and value.strip() == PLACEHOLDER and not key.lstrip().startswith("#"):
            line = f"{key}={_secret(key.strip())}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="overwrite an existing .env")
    parser.add_argument("--output", default=str(ROOT / ".env"))
    args = parser.parse_args()

    out = Path(args.output)
    if out.exists() and not args.force:
        print(f"{out} already exists; use --force to overwrite", file=sys.stderr)
        return 1
    content = render((ROOT / ".env.example").read_text(encoding="utf-8"))
    with out.open("w", encoding="utf-8", newline="\n") as fh:  # LF on every platform
        fh.write(content)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
