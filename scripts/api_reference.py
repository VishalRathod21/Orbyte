"""Write the API reference (docs/api/reference.md) from the exported OpenAPI document.

    uv run --project backend python scripts/export_openapi.py frontend/openapi.json
    uv run --project backend python scripts/api_reference.py <openapi.json> <reference.md>
    (in this repository: frontend/openapi.json and docs/api/reference.md)

The reference lists every operation by tag: method, path, summary and the documented response
codes. A unit test regenerates it and compares, so it cannot drift from the code.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

HEADER = """# Nexus API reference (v1)

Generated from the OpenAPI document by `scripts/api_reference.py`; do not edit by hand. The
contract for each feature (permissions, errors, behaviour) is in
[`docs/product/api-contract.md`](../product/api-contract.md); the compatibility rules in
[ADR-0049](../adr/0049-api-compatibility-and-developer-access.md).

"""
METHODS = ("get", "post", "put", "patch", "delete")


def render(document: dict[str, Any]) -> str:
    by_tag: dict[str, list[tuple[str, str, str, str]]] = {}
    for path, item in document.get("paths", {}).items():
        for method in METHODS:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            tag = (operation.get("tags") or ["other"])[0]
            summary = str(operation.get("summary") or operation.get("operationId") or "")
            codes = ", ".join(sorted(operation.get("responses", {})))
            by_tag.setdefault(tag, []).append((method.upper(), path, summary, codes))
    out = [HEADER, f"API version {document.get('info', {}).get('version', '?')}.\n"]
    for tag in sorted(by_tag):
        out.append(f"\n## {tag}\n\n| Method | Path | Summary | Responses |\n|---|---|---|---|\n")
        for method, path, summary, codes in sorted(by_tag[tag], key=lambda r: (r[1], r[0])):
            out.append(f"| {method} | `{path}` | {summary} | {codes} |\n")
    return "".join(out)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: api_reference.py <openapi.json> <reference.md>", file=sys.stderr)
        return 2
    document = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    Path(argv[2]).parent.mkdir(parents=True, exist_ok=True)
    Path(argv[2]).write_text(render(document), encoding="utf-8", newline="\n")
    print(f"wrote {argv[2]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
