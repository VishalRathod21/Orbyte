"""The API reference and the exported OpenAPI document stay in step with the code (Phase 10)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from nexus.main import create_app
from tests.conftest import build_settings

ROOT = Path(__file__).parents[3]


def _script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "api_reference", ROOT / "scripts" / "api_reference.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_exported_openapi_document_matches_the_code() -> None:
    exported = json.loads((ROOT / "frontend" / "openapi.json").read_text(encoding="utf-8"))
    current = create_app(build_settings()).openapi()
    assert sorted(exported["paths"]) == sorted(current["paths"]), (
        "frontend/openapi.json is stale: run scripts/export_openapi.py"
    )


def test_the_reference_matches_the_openapi_document() -> None:
    document = json.loads((ROOT / "frontend" / "openapi.json").read_text(encoding="utf-8"))
    committed = (ROOT / "docs" / "api" / "reference.md").read_text(encoding="utf-8")
    assert committed == _script().render(document), (
        "docs/api/reference.md is stale: run scripts/api_reference.py"
    )
