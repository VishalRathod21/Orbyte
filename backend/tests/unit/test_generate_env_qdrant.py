"""The env generator yields both Qdrant keys, distinct and strong (P0a; P4 / CI1)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "generate_env", REPO_ROOT / "scripts" / "generate_env.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_template_generates_two_distinct_qdrant_keys() -> None:
    generator = _load_generator()
    template = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for _ in range(3):
        values = {k: line.partition("=")[2] for k, line in generator.render(template) if k}
        admin, read_only = values["QDRANT_API_KEY"], values["QDRANT_READ_ONLY_API_KEY"]
        assert admin != read_only
        for key in (admin, read_only):
            assert len(key) >= 32
            assert "__GENERATE" not in key
            assert not key.startswith("-")


def test_host_section_leaves_qdrant_unconfigured() -> None:
    # Qdrant has no host port, so host-run backends must not get a Qdrant URL (ADR-0022).
    template = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    keys = {line.partition("=")[0].strip() for line in template.splitlines() if "=" in line}
    assert "NEXUS_QDRANT_URL" not in keys
    assert "NEXUS_QDRANT_API_KEY" not in keys
