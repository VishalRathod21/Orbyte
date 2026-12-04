"""LLM gateway settings: keys only from NEXUS_ variables, safe base URLs, bounded deadline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nexus.core.config import Settings
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.providers.openai_compatible import (
    PROVIDER_ENDPOINTS,
    OpenAICompatibleProvider,
)
from nexus.modules.gateway.service import build_gateway_service
from tests.conftest import build_settings

KEY = "provider-key-0123456789abcdef"
DEPLOYED: dict[str, Any] = {"env": "production", "log_format": "json"}


def test_defaults_configure_no_provider_and_no_models() -> None:
    settings = build_settings()
    assert settings.llm_models_file is None
    assert settings.llm_groq_api_key is None
    assert settings.llm_gemini_api_key is None
    assert settings.llm_request_timeout_seconds == 60.0
    assert settings.llm_max_concurrent_requests == 16


def test_keys_are_secret_and_never_rendered() -> None:
    settings = build_settings(llm_groq_api_key=KEY, llm_gemini_api_key=KEY)
    assert KEY not in repr(settings)
    assert KEY not in str(settings)
    assert KEY not in settings.model_dump_json()
    assert settings.llm_groq_api_key is not None
    assert settings.llm_groq_api_key.get_secret_value() == KEY


def test_only_nexus_prefixed_variables_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bare SDK variables are never a source of the platform key (ADR-0021)."""
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, KEY)
    settings = build_settings()
    assert settings.llm_groq_api_key is None
    assert settings.llm_gemini_api_key is None
    monkeypatch.setenv("NEXUS_LLM_GROQ_API_KEY", KEY)
    assert build_settings().llm_groq_api_key is not None


HOSTILE_URLS = [
    "http://api.groq.com/openai/v1",  # plain HTTP
    "http://127.0.0.1:9999/v1",
    "https://localhost:8443/v1",
    "https://127.0.0.1/v1",
    "https://[::1]/v1",
    "https://169.254.169.254/latest/meta-data",  # link-local metadata service
    "https://metadata.google.internal/computeMetadata/v1",
    "https://evil.example/openai/v1",
    "https://api.groq.com.evil.example/openai/v1",
    "https://user:pw@api.groq.com/openai/v1",
    "https://api.groq.com:8443/openai/v1",  # unexpected port
    "https://api.groq.com/openai/v1?key=x",
    "https://api.groq.com/openai/v1#frag",
    "https://api.groq.com/openai/v1\n",  # trailing newline
    "https://api.groq.com/openai/v1 ",
    "https://api.groq.com/../admin",  # unexpected path
    "https://api.groq.com/openai/v2",
    "file:///etc/passwd",
]


def test_there_is_no_base_url_setting() -> None:
    """An external provider's destination is not configuration: no field exists that could hold
    a URL for it. The one URL setting is the local Ollama address (G2.7, ADR-0030), which settings
    restrict to local hosts and which carries no key (tests/unit/test_llm_ollama.py)."""
    fields = set(Settings.model_fields)
    assert {"llm_groq_api_key", "llm_gemini_api_key", "llm_models_file"} <= fields
    url_fields = [f for f in fields if f.startswith("llm_") and ("url" in f or "host" in f)]
    assert url_fields == ["llm_ollama_url"]
    settings = build_settings()
    for name in ("llm_groq_base_url", "llm_gemini_base_url"):
        assert not hasattr(settings, name)


@pytest.mark.parametrize("url", HOSTILE_URLS)
async def test_no_configured_url_can_change_the_destination(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Environment variables and constructor values naming another host are simply not read."""
    path = tmp_path / "models.toml"
    path.write_text(
        '[[models]]\nalias = "fast"\nprovider = "groq"\nmodel = "vendor/m"\n'
        "max_output_tokens = 8\nverified_on = 2026-11-25\n"
        '[[models]]\nalias = "general"\nprovider = "gemini"\nmodel = "vendor/g"\n'
        "max_output_tokens = 8\nverified_on = 2026-11-25\n",
        encoding="utf-8",
    )
    for var in ("BASE_URL", "URL", "ENDPOINT", "HOST", "API_BASE"):
        for provider in ("GROQ", "GEMINI"):
            monkeypatch.setenv(f"NEXUS_LLM_{provider}_{var}", url)
            monkeypatch.setenv(f"{provider}_{var}", url)
    for var in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(var, url)
    settings = build_settings(
        llm_models_file=path, llm_groq_api_key=KEY, llm_gemini_api_key=KEY,
        llm_groq_base_url=url, llm_gemini_base_url=url,
    )  # fmt: skip
    service = build_gateway_service(settings, db=None)  # type: ignore[arg-type]
    try:
        urls = {
            name: provider.url
            for name, provider in service.providers.items()
            if isinstance(provider, OpenAICompatibleProvider)
        }
        assert urls == dict(PROVIDER_ENDPOINTS)
    finally:
        await service.aclose()


def test_short_key_error_names_the_variable_not_the_value() -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(llm_gemini_api_key="short")
    assert "NEXUS_LLM_GEMINI_API_KEY must be at least 8 bytes" in str(exc.value)


@pytest.mark.parametrize(
    "override",
    [{"llm_request_timeout_seconds": 0}, {"llm_request_timeout_seconds": 61},
     {"llm_connect_timeout_seconds": 0}, {"llm_connect_timeout_seconds": 31},
     {"llm_max_concurrent_requests": 0}, {"llm_max_concurrent_requests": 1025}],
)  # fmt: skip
def test_bounds(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        build_settings(**override)


async def test_wiring_builds_only_configured_providers(tmp_path: Path) -> None:
    path = tmp_path / "models.toml"
    path.write_text(
        '[[models]]\nalias = "echo"\nprovider = "fake"\nmodel = "echo"\nmax_output_tokens = 8\n'
        '[[models]]\nalias = "fast"\nprovider = "groq"\nmodel = "vendor/m"\n'
        "max_output_tokens = 8\nverified_on = 2026-11-25\n"
        '[[models]]\nalias = "general"\nprovider = "gemini"\nmodel = "vendor/g"\n'
        "max_output_tokens = 8\nverified_on = 2026-11-25\n",
        encoding="utf-8",
    )
    service = build_gateway_service(
        build_settings(llm_models_file=path, llm_groq_api_key=KEY),
        db=None,  # type: ignore[arg-type]
    )
    try:
        assert set(service.providers) == {"fake", "groq"}  # gemini has no key: absent, not blank
        assert isinstance(service.providers["fake"], FakeProvider)
        groq = service.providers["groq"]
        assert isinstance(groq, OpenAICompatibleProvider)
        assert groq.external is True
        assert service.providers["fake"].external is False
        assert KEY not in repr(groq)
        assert KEY not in repr(service)
        assert service.deadline_seconds == 60.0
    finally:
        await service.aclose()

    empty = build_gateway_service(build_settings(), db=None)  # type: ignore[arg-type]
    try:
        assert empty.providers == {}
        assert empty.routes.routes == ()
    finally:
        await empty.aclose()
