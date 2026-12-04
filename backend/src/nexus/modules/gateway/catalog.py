"""Model catalog files: strict parsing, validation and the canonical checksum (ADR-0020 §2-3).

A catalog file is TOML (``tomllib``, standard library). It is read from local disk only; nothing
here touches the network. Every rule that migration 0011 enforces with a CHECK constraint is
validated here first, so an operator gets every error at once with its location, and the database
constraints remain the backstop.

Money is integer only: prices are **pico-USD per token** (1,000 pUSD = 1 nUSD). TOML floats are
refused everywhere, because a binary float can't represent most decimal prices exactly.

The checksum is SHA-256 over a canonical JSON form of the validated catalog (sorted keys, compact
separators, deployments ordered by ``deployment_id``). It doesn't depend on file formatting,
comments or key order, and it can be recomputed from the database rows, so a loaded version can be
verified against its recorded checksum before activation.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

# Bounds shared with migration 0011 (CHECK constraints) and ADR-0020 §3.
MAX_FILE_BYTES: Final = 1024 * 1024
MAX_DEPLOYMENTS: Final = 500
MAX_TOKENS_BOUND: Final = 10_000_000  # tokens per category, context window
MAX_PRICE_PUSD: Final = 1_000_000_000  # $1,000 per million tokens
MAX_JSON_BYTES: Final = 4096
MAX_PRIORITY: Final = 99
MAX_MODEL_CHARS: Final = 200

# Providers the gateway can serve in M2 (ADR-0021: OpenAI and Anthropic). A deployment for any
# other provider could never be routed, so it is refused at load time.
SUPPORTED_PROVIDERS: Final = frozenset({"openai", "anthropic"})

ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ALIAS_RE: Final = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
PROVIDER_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
JSON_KEY_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_TOP_LEVEL_KEYS: Final = frozenset({"version_id", "deployments"})
_REQUIRED_DEPLOYMENT_KEYS: Final = (
    "deployment_id",
    "alias",
    "priority",
    "provider",
    "model",
    "context_window",
    "max_output_tokens",
    "price_in_pusd",
    "price_cached_in_pusd",
    "price_out_pusd",
)
_OPTIONAL_DEPLOYMENT_KEYS: Final = ("capabilities", "pinned_params")
_DEPLOYMENT_KEYS: Final = frozenset(_REQUIRED_DEPLOYMENT_KEYS + _OPTIONAL_DEPLOYMENT_KEYS)

JsonScalar = str | int | bool


class ConfigFileError(ValueError):
    """A configuration file was refused. ``problems`` lists every rule it broke."""

    def __init__(self, source: str, problems: Sequence[str]) -> None:
        self.source = source
        self.problems = tuple(problems)
        super().__init__(f"{source}: " + "; ".join(self.problems))


@dataclass(frozen=True, slots=True)
class Deployment:
    deployment_id: str
    alias: str
    priority: int
    provider: str
    model: str
    context_window: int
    max_output_tokens: int
    price_in_pusd: int
    price_cached_in_pusd: int
    price_out_pusd: int
    capabilities: Mapping[str, bool] = field(default_factory=dict)
    pinned_params: Mapping[str, JsonScalar] = field(default_factory=dict)

    def max_reservation_units(self) -> int:
        """The largest hard-mode reservation this deployment can produce, in nano-USD.

        ADR-0020 §3 with the effective ``max_tokens`` at its catalog maximum; informational only
        (the database computes every real reservation).
        """
        cw, out = self.context_window, self.max_output_tokens
        worst = max(
            cw * self.price_in_pusd, (cw - out) * self.price_in_pusd + out * self.price_out_pusd
        )
        return (worst + 999) // 1000

    def canonical(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "capabilities": dict(self.capabilities),
            "context_window": self.context_window,
            "deployment_id": self.deployment_id,
            "max_output_tokens": self.max_output_tokens,
            "model": self.model,
            "pinned_params": dict(self.pinned_params),
            "price_cached_in_pusd": self.price_cached_in_pusd,
            "price_in_pusd": self.price_in_pusd,
            "price_out_pusd": self.price_out_pusd,
            "priority": self.priority,
            "provider": self.provider,
        }


@dataclass(frozen=True, slots=True)
class Catalog:
    version_id: str
    deployments: tuple[Deployment, ...]

    def canonical_json(self) -> bytes:
        body = {
            "deployments": [
                d.canonical() for d in sorted(self.deployments, key=lambda d: d.deployment_id)
            ],
            "version_id": self.version_id,
        }
        return json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")

    def checksum(self) -> bytes:
        return hashlib.sha256(self.canonical_json()).digest()

    def aliases(self) -> dict[str, list[Deployment]]:
        chains: dict[str, list[Deployment]] = {}
        for d in sorted(self.deployments, key=lambda d: (d.alias, d.priority)):
            chains.setdefault(d.alias, []).append(d)
        return chains


# ------------------------------------------------------------------------------------ helpers


def read_toml(path: Path) -> dict[str, Any]:
    """Read a local TOML file with a size cap. Raises ConfigFileError on any problem."""
    source = str(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigFileError(source, [f"cannot read file ({type(exc).__name__})"]) from None
    if len(raw) > MAX_FILE_BYTES:
        raise ConfigFileError(source, [f"file is larger than {MAX_FILE_BYTES} bytes"])
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigFileError(source, ["file is not valid UTF-8"]) from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFileError(source, [f"invalid TOML: {exc}"]) from None


def strict_int(value: object) -> int | None:
    """An integer that is not a bool (TOML booleans are Python ints) and not a float."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _int_field(
    problems: list[str], where: str, data: Mapping[str, Any], key: str, *, low: int, high: int
) -> int:
    value = strict_int(data.get(key))
    if value is None:
        kind = type(data.get(key)).__name__
        problems.append(f"{where}.{key}: must be an integer (got {kind})")
        return 0
    if not low <= value <= high:
        problems.append(f"{where}.{key}: must be between {low} and {high} (got {value})")
    return value


def _text_field(
    problems: list[str], where: str, data: Mapping[str, Any], key: str, pattern: re.Pattern[str]
) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        problems.append(f"{where}.{key}: must be a string")
        return ""
    if not pattern.fullmatch(value):
        problems.append(f"{where}.{key}: {value!r} does not match {pattern.pattern}")
    return value


def json_size(value: Mapping[str, Any]) -> int:
    # PostgreSQL measures jsonb::text, which uses ", " and ": " separators.
    return len(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _capabilities(problems: list[str], where: str, value: object) -> dict[str, bool]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{where}.capabilities: must be a table")
        return {}
    out: dict[str, bool] = {}
    for key, flag in value.items():
        if not JSON_KEY_RE.fullmatch(key):
            problems.append(f"{where}.capabilities: invalid key {key!r}")
        elif not isinstance(flag, bool):
            problems.append(f"{where}.capabilities.{key}: must be true or false")
        else:
            out[key] = flag
    if json_size(out) > MAX_JSON_BYTES:
        problems.append(f"{where}.capabilities: larger than {MAX_JSON_BYTES} bytes")
    return out


def _pinned_params(problems: list[str], where: str, value: object) -> dict[str, JsonScalar]:
    """Flat key/scalar pairs only. Which keys a provider accepts is checked by the adapter
    allowlist (D4, step 5); here the shape and size are bounded."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{where}.pinned_params: must be a table")
        return {}
    out: dict[str, JsonScalar] = {}
    for key, item in value.items():
        if not JSON_KEY_RE.fullmatch(key):
            problems.append(f"{where}.pinned_params: invalid key {key!r}")
        elif isinstance(item, bool | str) or strict_int(item) is not None:
            out[key] = item
        else:
            problems.append(
                f"{where}.pinned_params.{key}: must be a string, integer or boolean "
                f"(got {type(item).__name__})"
            )
    if json_size(out) > MAX_JSON_BYTES:
        problems.append(f"{where}.pinned_params: larger than {MAX_JSON_BYTES} bytes")
    return out


def _deployment(problems: list[str], index: int, data: object) -> Deployment | None:
    where = f"deployments[{index}]"
    if not isinstance(data, dict):
        problems.append(f"{where}: must be a table")
        return None
    unknown = sorted(set(data) - _DEPLOYMENT_KEYS)
    if unknown:
        problems.append(f"{where}: unknown keys {unknown}")
    missing = [k for k in _REQUIRED_DEPLOYMENT_KEYS if k not in data]
    if missing:
        problems.append(f"{where}: missing keys {missing}")
        return None
    before = len(problems)
    dep_id = _text_field(problems, where, data, "deployment_id", ID_RE)
    alias = _text_field(problems, where, data, "alias", ALIAS_RE)
    provider = _text_field(problems, where, data, "provider", PROVIDER_RE)
    if provider and PROVIDER_RE.fullmatch(provider) and provider not in SUPPORTED_PROVIDERS:
        problems.append(
            f"{where}.provider: {provider!r} is not supported "
            f"(one of {sorted(SUPPORTED_PROVIDERS)})"
        )
    model = data.get("model")
    if (
        not isinstance(model, str)
        or not 1 <= len(model) <= MAX_MODEL_CHARS
        or model != model.strip()
    ):
        problems.append(
            f"{where}.model: must be 1 to {MAX_MODEL_CHARS} characters without surrounding spaces"
        )
        model = ""
    priority = _int_field(problems, where, data, "priority", low=0, high=MAX_PRIORITY)
    cw = _int_field(problems, where, data, "context_window", low=2, high=MAX_TOKENS_BOUND)
    out = _int_field(problems, where, data, "max_output_tokens", low=1, high=MAX_TOKENS_BOUND)
    p_in = _int_field(problems, where, data, "price_in_pusd", low=1, high=MAX_PRICE_PUSD)
    p_cached = _int_field(problems, where, data, "price_cached_in_pusd", low=0, high=MAX_PRICE_PUSD)
    p_out = _int_field(problems, where, data, "price_out_pusd", low=1, high=MAX_PRICE_PUSD)
    if cw and out and out >= cw:
        problems.append(
            f"{where}.max_output_tokens: must be smaller than context_window "
            "(the reservation needs input room)"
        )
    if p_in and p_cached > p_in:
        problems.append(f"{where}.price_cached_in_pusd: must not exceed price_in_pusd")
    caps = _capabilities(problems, where, data.get("capabilities"))
    pinned = _pinned_params(problems, where, data.get("pinned_params"))
    if len(problems) != before:
        return None
    return Deployment(
        deployment_id=dep_id,
        alias=alias,
        priority=priority,
        provider=provider,
        model=str(model),
        context_window=cw,
        max_output_tokens=out,
        price_in_pusd=p_in,
        price_cached_in_pusd=p_cached,
        price_out_pusd=p_out,
        capabilities=caps,
        pinned_params=pinned,
    )


# ----------------------------------------------------------------------------------- public API


def parse_catalog(data: Mapping[str, Any], *, source: str = "catalog") -> Catalog:
    """Validate a parsed catalog document. Raises ConfigFileError listing every problem."""
    problems: list[str] = []
    unknown = sorted(set(data) - _TOP_LEVEL_KEYS)
    if unknown:
        problems.append(f"unknown top-level keys {unknown}")
    version_id = _text_field(problems, "catalog", data, "version_id", ID_RE)
    raw = data.get("deployments")
    if not isinstance(raw, list) or not raw:
        problems.append("catalog.deployments: at least one [[deployments]] entry is required")
        raw = []
    elif len(raw) > MAX_DEPLOYMENTS:
        problems.append(f"catalog.deployments: more than {MAX_DEPLOYMENTS} entries")
    deployments = [d for i, item in enumerate(raw) if (d := _deployment(problems, i, item))]
    seen_ids: set[str] = set()
    seen_slots: set[tuple[str, int]] = set()
    for d in deployments:
        if d.deployment_id in seen_ids:
            problems.append(f"duplicate deployment_id {d.deployment_id!r}")
        seen_ids.add(d.deployment_id)
        if (d.alias, d.priority) in seen_slots:
            problems.append(f"alias {d.alias!r} has two deployments with priority {d.priority}")
        seen_slots.add((d.alias, d.priority))
    if problems:
        raise ConfigFileError(source, problems)
    return Catalog(version_id=version_id, deployments=tuple(deployments))


def load_catalog_file(path: Path) -> Catalog:
    """Read and validate a local catalog file (no network access)."""
    return parse_catalog(read_toml(path), source=str(path))


def catalog_from_rows(version_id: str, rows: Sequence[Mapping[str, Any]]) -> Catalog:
    """Rebuild a catalog from its database rows, to recompute and verify its checksum."""
    return Catalog(
        version_id=version_id,
        deployments=tuple(
            Deployment(
                deployment_id=r["deployment_id"],
                alias=r["alias"],
                priority=int(r["priority"]),
                provider=r["provider"],
                model=r["model"],
                context_window=int(r["context_window"]),
                max_output_tokens=int(r["max_output_tokens"]),
                price_in_pusd=int(r["price_in_pusd"]),
                price_cached_in_pusd=int(r["price_cached_in_pusd"]),
                price_out_pusd=int(r["price_out_pusd"]),
                capabilities=dict(r["capabilities"]),
                pinned_params=dict(r["pinned_params"]),
            )
            for r in rows
        ),
    )
