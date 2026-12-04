"""Model routes file: strict parsing, no model ids in code (task G1, ADR-0024)."""

from __future__ import annotations

import datetime as dt
import socket
from pathlib import Path
from typing import Any

import pytest

from nexus.core.config import ConfigurationError
from nexus.modules.gateway.catalog import ConfigFileError
from nexus.modules.gateway.model_routes import (
    ModelRoute,
    ModelRoutes,
    load_model_routes_file,
    parse_model_routes,
)
from nexus.modules.gateway.service import load_routes
from tests.conftest import build_settings

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = REPO_ROOT / "deploy" / "llm" / "models.example.toml"


def _model(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "alias": "fast",
        "provider": "groq",
        "model": "vendor/some-model",
        "max_output_tokens": 512,
        "verified_on": dt.date(2026, 11, 25),
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not ...}


def _problems(*models: Any, **top: Any) -> str:
    with pytest.raises(ConfigFileError) as exc:
        parse_model_routes({"models": list(models), **top})
    return str(exc.value)


def test_valid_route_and_defaults() -> None:
    routes = parse_model_routes({"models": [_model(), _model(alias="echo", provider="fake")]})
    fast = routes.get("fast")
    assert fast is not None
    assert (fast.provider, fast.model, fast.max_output_tokens) == ("groq", "vendor/some-model", 512)
    assert fast.external is True
    assert fast.output_cap_param == "max_completion_tokens"
    assert fast.temperature is False
    echo = routes.get("echo")
    assert echo is not None
    assert echo.external is False
    assert routes.get("missing") is None
    assert routes.providers() == {"groq", "fake"}


@pytest.mark.parametrize(
    "provider",
    ["groq", "gemini", "openai", "local", "Fake", "fake ", "", "mystery", "Ollama", "ollama ",
     "ollama2"],
)  # fmt: skip
def test_every_provider_except_the_exact_local_ones_is_external(provider: str) -> None:
    """Fail closed: the privacy flag never depends on a list of known external providers. Only
    the exact names in LOCAL_PROVIDERS (the offline fake and the deployment's own Ollama, G2.7)
    are local; lookalikes are external."""
    assert ModelRoute("x", provider, "m", 8, None).external is True
    assert ModelRoute("x", "fake", "m", 8, None).external is False
    assert ModelRoute("x", "ollama", "m", 8, None).external is False


def test_optional_fields() -> None:
    routes = parse_model_routes(
        {"models": [_model(provider="gemini", output_cap_param="max_tokens", temperature=True)]}
    )
    route = routes.routes[0]
    assert (route.output_cap_param, route.temperature, route.external) == ("max_tokens", True, True)


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"alias": "Fast"}, "alias: must match"),
        ({"alias": 3}, "alias: must match"),
        ({"provider": "openai"}, "'openai' is not supported"),
        ({"provider": "ollama2"}, "'ollama2' is not supported"),
        ({"model": ""}, "model: must be 1 to 200"),
        ({"model": " padded "}, "model: must be 1 to 200"),
        ({"model": "placeholder-groq-model"}, "replace the placeholder"),
        ({"max_output_tokens": 0}, "max_output_tokens: must be an integer"),
        ({"max_output_tokens": 1.5}, "max_output_tokens: must be an integer"),
        ({"max_output_tokens": True}, "max_output_tokens: must be an integer"),
        ({"verified_on": "2026-11-25"}, "verified_on: must be a date"),
        ({"verified_on": dt.datetime(2026, 11, 25, 1, 2, 3)}, "verified_on: must be a date"),
        ({"verified_on": ...}, "verified_on: required for an external provider"),
        ({"output_cap_param": "max_output_tokens"}, "output_cap_param: must be one of"),
        ({"temperature": 1}, "temperature: must be true or false"),
        ({"base_url": "https://evil.example"}, "unknown keys ['base_url']"),
        ({"api_key": "x"}, "unknown keys ['api_key']"),
    ],
)
def test_invalid_routes_are_refused(override: dict[str, Any], expected: str) -> None:
    assert expected in _problems(_model(**override))


def test_every_problem_is_reported_at_once() -> None:
    text = _problems(_model(alias="BAD", provider="nope"), "not a table", extra=1)
    for part in ("unknown top-level keys ['extra']", "alias", "'nope'", "models[1]: must be"):
        assert part in text


def test_missing_keys_duplicates_and_empty() -> None:
    assert "missing keys ['model']" in _problems(_model(model=...))
    assert "duplicate alias 'fast'" in _problems(_model(), _model(provider="gemini"))
    assert "at least one [[models]] entry" in _problems()
    with pytest.raises(ConfigFileError, match="more than 100"):
        parse_model_routes({"models": [_model(alias=f"m{i}") for i in range(101)]})


def test_fake_needs_no_verified_date_and_may_use_any_model_name() -> None:
    routes = parse_model_routes(
        {"models": [_model(provider="fake", model="placeholder", verified_on=...)]}
    )
    assert routes.routes[0].verified_on is None


def test_file_round_trip_and_no_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    path = tmp_path / "models.toml"
    path.write_text(
        '[[models]]\nalias = "fast"\nprovider = "groq"\nmodel = "vendor/m"\n'
        "max_output_tokens = 256\nverified_on = 2026-11-25\ntemperature = true\n",
        encoding="utf-8",
    )
    route = load_model_routes_file(path).routes[0]
    assert route.verified_on == dt.date(2026, 11, 25)
    assert route.temperature is True
    with pytest.raises(ConfigFileError, match="cannot read file"):
        load_model_routes_file(tmp_path / "missing.toml")


def test_shipped_example_has_only_placeholders_and_is_refused() -> None:
    """The repository ships no real model id: the example can't be loaded as it is."""
    with pytest.raises(ConfigFileError) as exc:
        load_model_routes_file(EXAMPLE)
    assert str(exc.value).count("replace the placeholder") == 2


def test_load_routes_from_settings(tmp_path: Path) -> None:
    assert load_routes(build_settings()) == ModelRoutes()
    path = tmp_path / "models.toml"
    path.write_text(
        '[[models]]\nalias = "echo"\nprovider = "fake"\nmodel = "echo"\nmax_output_tokens = 64\n',
        encoding="utf-8",
    )
    assert load_routes(build_settings(llm_models_file=path)).get("echo") is not None
    for env in ("staging", "production"):
        deployed = build_settings(
            env=env, log_format="json", llm_models_file=path, auth_cookie_secure=True
        )
        with pytest.raises(ConfigurationError, match="fake provider"):
            load_routes(deployed)


def test_evidence_chaining_is_an_optional_true_or_false_capability() -> None:
    """G3.5 follow-up: the route option that selects the "chained" answer prompt profile."""
    from nexus.modules.gateway.model_routes import parse_model_routes

    base = {"alias": "local", "provider": "ollama", "model": "m", "max_output_tokens": 256}
    assert parse_model_routes({"models": [base]}).routes[0].evidence_chaining is False
    declared = parse_model_routes({"models": [{**base, "evidence_chaining": True}]})
    assert declared.routes[0].evidence_chaining is True
    with pytest.raises(ConfigFileError, match="evidence_chaining: must be true or false"):
        parse_model_routes({"models": [{**base, "evidence_chaining": "yes"}]})
