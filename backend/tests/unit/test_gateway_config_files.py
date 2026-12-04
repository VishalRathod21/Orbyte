"""M2 step 2: catalog and platform-budget file validation (offline, no database)."""

from __future__ import annotations

import copy
import socket
import tomllib
import uuid
from pathlib import Path
from typing import Any

import pytest

from nexus import cli
from nexus.modules.gateway import config_store
from nexus.modules.gateway.catalog import (
    MAX_DEPLOYMENTS,
    MAX_FILE_BYTES,
    MAX_PRICE_PUSD,
    MAX_TOKENS_BOUND,
    ConfigFileError,
    load_catalog_file,
    parse_catalog,
)
from nexus.modules.gateway.platform_budget import (
    MAX_UNITS,
    load_platform_budget_file,
    parse_platform_budget,
    usd,
)

REPO = Path(__file__).resolve().parents[3]
EXAMPLE_CATALOG = REPO / "deploy" / "catalog" / "catalog.example.toml"
EXAMPLE_PLATFORM = REPO / "deploy" / "catalog" / "platform-budget.example.toml"

DEPLOYMENT: dict[str, Any] = {
    "deployment_id": "chat-a",
    "alias": "chat-default",
    "priority": 0,
    "provider": "openai",
    "model": "model-a",
    "context_window": 1000,
    "max_output_tokens": 100,
    "price_in_pusd": 1000,
    "price_cached_in_pusd": 100,
    "price_out_pusd": 4000,
}


def _catalog(**changes: Any) -> dict[str, Any]:
    dep = {**copy.deepcopy(DEPLOYMENT), **changes}
    return {"version_id": "cat-1", "deployments": [dep]}


def _problems(data: dict[str, Any]) -> str:
    with pytest.raises(ConfigFileError) as info:
        parse_catalog(data)
    return " | ".join(info.value.problems)


# --------------------------------------------------------------------------------- valid data


def test_minimal_catalog_parses() -> None:
    catalog = parse_catalog(_catalog())
    (dep,) = catalog.deployments
    assert (dep.price_in_pusd, dep.price_cached_in_pusd, dep.price_out_pusd) == (1000, 100, 4000)
    assert dep.capabilities == {}
    assert dep.pinned_params == {}
    # Hard-mode reservation at the catalog maximum, in nano-USD, rounded up (ADR-0020 §3).
    assert dep.max_reservation_units() == 1300


def test_shipped_examples_validate() -> None:
    catalog = load_catalog_file(EXAMPLE_CATALOG)
    assert catalog.version_id.startswith("example")
    assert [d.priority for d in catalog.aliases()["chat-default"]] == [0, 1]
    budget = load_platform_budget_file(EXAMPLE_PLATFORM)
    assert budget.daily_limit_units <= budget.monthly_limit_units


def test_checksum_ignores_formatting_and_order_but_not_content(tmp_path: Path) -> None:
    second = {**DEPLOYMENT, "deployment_id": "chat-b", "priority": 1}
    a = parse_catalog({"version_id": "cat-1", "deployments": [DEPLOYMENT, second]})
    b = parse_catalog({"deployments": [dict(reversed(second.items())), DEPLOYMENT],
                       "version_id": "cat-1"})  # fmt: skip
    assert a.checksum() == b.checksum()
    assert len(a.checksum()) == 32
    repriced = {**second, "price_out_pusd": 4001}
    changed = parse_catalog({"version_id": "cat-1", "deployments": [DEPLOYMENT, repriced]})
    assert changed.checksum() != a.checksum()
    path = tmp_path / "c.toml"
    path.write_text(
        '# comment\nversion_id = "cat-1"\n[[deployments]]\n'
        + "\n".join(f"{k} = {v!r}".replace("'", '"') for k, v in DEPLOYMENT.items())
        + "\n[[deployments]]\n"
        + "\n".join(f"{k}   =   {v!r}".replace("'", '"') for k, v in second.items()),
        encoding="utf-8",
    )
    assert load_catalog_file(path).checksum() == a.checksum()


def test_capabilities_and_pinned_params_are_kept() -> None:
    dep = parse_catalog(
        _catalog(
            capabilities={"json": True, "vision": False},
            pinned_params={"region": "eu", "tier_hint": 2, "strict": True},
        )
    ).deployments[0]
    assert dep.capabilities == {"json": True, "vision": False}
    assert dep.pinned_params == {"region": "eu", "tier_hint": 2, "strict": True}


def test_bounds_are_inclusive() -> None:
    parse_catalog(_catalog(context_window=MAX_TOKENS_BOUND, max_output_tokens=MAX_TOKENS_BOUND - 1,
                           price_in_pusd=MAX_PRICE_PUSD, price_cached_in_pusd=MAX_PRICE_PUSD,
                           price_out_pusd=MAX_PRICE_PUSD, priority=99))  # fmt: skip
    parse_catalog(_catalog(context_window=2, max_output_tokens=1, price_in_pusd=1,
                           price_cached_in_pusd=0, price_out_pusd=1))  # fmt: skip


# ------------------------------------------------------------------------------- invalid data


@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        ({"price_in_pusd": 1.5}, "price_in_pusd: must be an integer (got float)"),
        ({"price_out_pusd": True}, "price_out_pusd: must be an integer (got bool)"),
        ({"price_in_pusd": "1000"}, "price_in_pusd: must be an integer (got str)"),
        ({"price_in_pusd": 0}, "price_in_pusd: must be between 1"),
        ({"price_out_pusd": MAX_PRICE_PUSD + 1}, "price_out_pusd: must be between 1"),
        ({"price_cached_in_pusd": -1}, "price_cached_in_pusd: must be between 0"),
        ({"price_cached_in_pusd": 1001}, "must not exceed price_in_pusd"),
        ({"context_window": MAX_TOKENS_BOUND + 1}, "context_window: must be between 2"),
        ({"context_window": 1}, "context_window: must be between 2"),
        ({"max_output_tokens": 0}, "max_output_tokens: must be between 1"),
        ({"max_output_tokens": 1000}, "must be smaller than context_window"),
        ({"priority": 100}, "priority: must be between 0 and 99"),
        ({"priority": -1}, "priority: must be between 0 and 99"),
        ({"deployment_id": "bad id"}, "deployment_id"),
        ({"deployment_id": "-leading"}, "deployment_id"),
        ({"alias": "Chat"}, "alias"),
        ({"provider": "ollama"}, "'ollama' is not supported"),
        ({"provider": "Open AI"}, "provider"),
        ({"model": ""}, "model: must be 1 to 200"),
        ({"model": " padded "}, "model: must be 1 to 200"),
        ({"model": "m" * 201}, "model: must be 1 to 200"),
        ({"capabilities": {"json": "yes"}}, "capabilities.json: must be true or false"),
        ({"capabilities": {"Bad-Key": True}}, "capabilities: invalid key"),
        ({"capabilities": ["json"]}, "capabilities: must be a table"),
        ({"pinned_params": {"nested": {"a": 1}}}, "pinned_params.nested: must be a string"),
        ({"pinned_params": {"ratio": 0.5}}, "pinned_params.ratio: must be a string"),
        ({"pinned_params": {"region": "x" * 5000}}, "pinned_params: larger than 4096"),
        ({"surprise": 1}, "unknown keys ['surprise']"),
    ],
)
def test_invalid_deployment_fields_are_refused(changes: dict[str, Any], fragment: str) -> None:
    assert fragment in _problems(_catalog(**changes))


def test_missing_required_fields_are_listed() -> None:
    data = _catalog()
    del data["deployments"][0]["price_out_pusd"]
    del data["deployments"][0]["alias"]
    assert "missing keys ['alias', 'price_out_pusd']" in _problems(data)


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        ({"version_id": "cat-1"}, "at least one [[deployments]]"),
        ({"version_id": "cat-1", "deployments": []}, "at least one [[deployments]]"),
        ({"deployments": [DEPLOYMENT]}, "catalog.version_id: must be a string"),
        ({"version_id": "has space", "deployments": [DEPLOYMENT]}, "catalog.version_id"),
        ({"version_id": "v" * 65, "deployments": [DEPLOYMENT]}, "catalog.version_id"),
        ({"version_id": "cat-1", "deployments": [DEPLOYMENT], "extra": 1}, "unknown top-level"),
        ({"version_id": "cat-1", "deployments": [DEPLOYMENT, DEPLOYMENT]},
         "duplicate deployment_id"),
        (
            {"version_id": "cat-1",
             "deployments": [DEPLOYMENT, {**DEPLOYMENT, "deployment_id": "chat-b"}]},
            "has two deployments with priority 0",
        ),
        ({"version_id": "cat-1", "deployments": ["nope"]}, "deployments[0]: must be a table"),
    ],
)  # fmt: skip
def test_invalid_catalog_structure_is_refused(data: dict[str, Any], fragment: str) -> None:
    assert fragment in _problems(data)


def test_too_many_deployments_is_refused() -> None:
    deps = [{**DEPLOYMENT, "deployment_id": f"d{i}", "alias": f"a{i}"}
            for i in range(MAX_DEPLOYMENTS + 1)]  # fmt: skip
    assert f"more than {MAX_DEPLOYMENTS}" in _problems({"version_id": "c", "deployments": deps})


def test_every_problem_is_reported_at_once() -> None:
    problems = _problems(_catalog(price_in_pusd=0, alias="X", priority=500))
    for field in ("price_in_pusd", "alias", "priority"):
        assert field in problems


def test_file_level_errors(tmp_path: Path) -> None:
    missing = tmp_path / "missing.toml"
    with pytest.raises(ConfigFileError, match="cannot read file"):
        load_catalog_file(missing)
    big = tmp_path / "big.toml"
    big.write_bytes(b"#" * (MAX_FILE_BYTES + 1))
    with pytest.raises(ConfigFileError, match="larger than"):
        load_catalog_file(big)
    bad = tmp_path / "bad.toml"
    bad.write_bytes(b"version_id = \n")
    with pytest.raises(ConfigFileError, match="invalid TOML"):
        load_catalog_file(bad)
    latin = tmp_path / "latin.toml"
    latin.write_bytes(b'version_id = "caf\xe9"\n')
    with pytest.raises(ConfigFileError, match="not valid UTF-8"):
        load_catalog_file(latin)
    floaty = tmp_path / "float.toml"
    floaty.write_text(EXAMPLE_CATALOG.read_text(encoding="utf-8").replace(
        "price_in_pusd = 2_000_000", "price_in_pusd = 2.0"), encoding="utf-8")  # fmt: skip
    with pytest.raises(ConfigFileError, match=r"price_in_pusd: must be an integer \(got float\)"):
        load_catalog_file(floaty)


# --------------------------------------------------------------------------- platform budget


def test_platform_budget_parses_and_formats_usd() -> None:
    budget = parse_platform_budget(
        {"version_id": "p-1", "daily_limit_units": 1, "monthly_limit_units": MAX_UNITS}
    )
    assert (budget.daily_limit_units, budget.monthly_limit_units) == (1, MAX_UNITS)
    assert usd(50_000_000_000) == "$50"
    assert usd(1_500_000_001) == "$1.500000001"


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        ({"daily_limit_units": 1, "monthly_limit_units": 2}, "version_id"),
        ({"version_id": "p", "monthly_limit_units": 2}, "daily_limit_units: must be an integer"),
        ({"version_id": "p", "daily_limit_units": 1}, "monthly_limit_units: must be an integer"),
        ({"version_id": "p", "daily_limit_units": 1.0, "monthly_limit_units": 2},
         "daily_limit_units: must be an integer"),
        ({"version_id": "p", "daily_limit_units": True, "monthly_limit_units": 2},
         "daily_limit_units: must be an integer"),
        ({"version_id": "p", "daily_limit_units": 0, "monthly_limit_units": 2},
         "daily_limit_units: must be between 1"),
        ({"version_id": "p", "daily_limit_units": 1, "monthly_limit_units": MAX_UNITS + 1},
         "monthly_limit_units: must be between 1"),
        ({"version_id": "p", "daily_limit_units": 3, "monthly_limit_units": 2},
         "must not exceed monthly_limit_units"),
        ({"version_id": "p", "daily_limit_units": 1, "monthly_limit_units": 2, "x": 1},
         "unknown keys ['x']"),
    ],
)  # fmt: skip
def test_invalid_platform_budget_is_refused(data: dict[str, Any], fragment: str) -> None:
    with pytest.raises(ConfigFileError) as info:
        parse_platform_budget(data)
    assert fragment in " | ".join(info.value.problems)


# ------------------------------------------------------------------- offline, guards and CLI


def test_loading_files_never_opens_a_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    load_catalog_file(EXAMPLE_CATALOG)
    load_platform_budget_file(EXAMPLE_PLATFORM)
    cli.main(["catalog", "validate", str(EXAMPLE_CATALOG)])
    cli.main(["platform-budget", "validate", str(EXAMPLE_PLATFORM)])


def test_example_version_ids_can_never_be_loaded() -> None:
    for version in ("example-0", "Example-prod", "example"):
        with pytest.raises(config_store.OperatorConfigError, match="example version id"):
            config_store.refuse_example_version(version)
    config_store.refuse_example_version("2026.11.23-1")


def test_counter_key_ownership() -> None:
    tenant = uuid.uuid4()
    assert config_store.counter_tenant("p:d:2026-11-23") is None
    assert config_store.counter_tenant(f"t:{tenant}:{uuid.uuid4()}:2026-11") == tenant
    assert config_store.counter_tenant(f"k:{tenant}:{uuid.uuid4()}:{uuid.uuid4()}:x") == tenant
    for bad in ("", "p:", "t:not-a-uuid:x", "x:1", "t"):
        with pytest.raises(config_store.OperatorConfigError, match="not a budget counter key"):
            config_store.counter_tenant(bad)


def test_cli_validate_reports_problems(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["catalog", "validate", str(EXAMPLE_CATALOG)])
    assert "Valid catalog example-0: 2 deployment(s)" in capsys.readouterr().out
    bad = tmp_path / "bad.toml"
    data = tomllib.loads(EXAMPLE_CATALOG.read_text(encoding="utf-8"))
    bad.write_text(
        EXAMPLE_CATALOG.read_text(encoding="utf-8").replace('provider = "anthropic"',
                                                            'provider = "other"'),
        encoding="utf-8",
    )  # fmt: skip
    assert data["deployments"][1]["provider"] == "anthropic"
    with pytest.raises(SystemExit, match="'other' is not supported"):
        cli.main(["catalog", "validate", str(bad)])
    with pytest.raises(SystemExit, match="cannot read file"):
        cli.main(["platform-budget", "validate", str(tmp_path / "none.toml")])
