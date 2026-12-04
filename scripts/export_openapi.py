"""Write the backend's OpenAPI document to a file (G2.15; the frontend generates its types from it).

The production API disables ``/openapi.json``; this builds the same document offline from
``create_app().openapi()`` without starting the application (no database, Redis or broker
connections are opened: the lifespan never runs).

Usage (from the repository root)::

    uv run --project backend python scripts/export_openapi.py frontend/openapi.json

Settings are read from the environment and ``.env`` as usual; nothing secret ends up in the
document (it describes routes and schemas only).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from nexus.main import create_app


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: export_openapi.py <output.json>", file=sys.stderr)
        return 2
    document = create_app().openapi()
    out = Path(sys.argv[1])
    out.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(document.get('paths', {}))} paths)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
