"""Platform budget files: the mandatory daily and monthly ceilings (ADR-0020 §2-3).

TOML, standard library only, local disk only. Limits are integer **nano-USD** (``*_units``), the
same unit as the counters; floats are refused. Both ceilings are mandatory.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from nexus.modules.gateway.catalog import ID_RE, ConfigFileError, read_toml, strict_int

MAX_UNITS: Final = 4_000_000_000_000_000_000  # migration 0011 bound (about $4 billion)
NANO_PER_USD: Final = 1_000_000_000
_KEYS: Final = frozenset({"version_id", "daily_limit_units", "monthly_limit_units"})


@dataclass(frozen=True, slots=True)
class PlatformBudget:
    version_id: str
    daily_limit_units: int
    monthly_limit_units: int


def usd(units: int) -> str:
    """Exact decimal USD text for nano-USD units (display only)."""
    whole, frac = divmod(units, NANO_PER_USD)
    return f"${whole:,}.{frac:09d}".rstrip("0").rstrip(".")


def parse_platform_budget(
    data: Mapping[str, Any], *, source: str = "platform budget"
) -> PlatformBudget:
    problems: list[str] = []
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        problems.append(f"unknown keys {unknown}")
    version_id = data.get("version_id")
    if not isinstance(version_id, str) or not ID_RE.fullmatch(version_id):
        problems.append(f"version_id: must be a string matching {ID_RE.pattern}")
        version_id = ""
    limits: dict[str, int] = {}
    for key in ("daily_limit_units", "monthly_limit_units"):
        value = strict_int(data.get(key))
        if value is None:
            problems.append(f"{key}: must be an integer number of nano-USD (required)")
        elif not 1 <= value <= MAX_UNITS:
            problems.append(f"{key}: must be between 1 and {MAX_UNITS} (got {value})")
        else:
            limits[key] = value
    if len(limits) == 2 and limits["daily_limit_units"] > limits["monthly_limit_units"]:
        problems.append("daily_limit_units: must not exceed monthly_limit_units")
    if problems:
        raise ConfigFileError(source, problems)
    return PlatformBudget(
        version_id=str(version_id),
        daily_limit_units=limits["daily_limit_units"],
        monthly_limit_units=limits["monthly_limit_units"],
    )


def load_platform_budget_file(path: Path) -> PlatformBudget:
    """Read and validate a local platform budget file (no network access)."""
    return parse_platform_budget(read_toml(path), source=str(path))
