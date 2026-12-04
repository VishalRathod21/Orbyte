"""Operator configuration store: load immutable versions, verify, activate, unfreeze.

Every function here runs with **migration credentials only** (``nexus_owner``; ADR-0020 D1, D6) on
a connection from ``nexus.core.migration_db``, and refuses any other role before touching data.
The runtime roles can't do any of this anyway (grants and RLS, tests S-17 and S-20); the role
check gives operators a clear error instead of a permission failure.

Transactions and locks (ADR-0020 §4, lock order L1-L9, R6):
* **Load** inserts a new version (``*_versions`` and, for a catalog, its deployments) in one
  transaction. It takes no advisory lock: a version nobody has activated is invisible to admission.
  Versions are immutable (trigger) and never deleted; reloading the same version with identical
  content is a no-op, and different content under an existing ``version_id`` is refused.
* **Activate** runs in one transaction with ``lock_timeout = 5s``: L1 ``F`` exclusive first
  (``pg_advisory_xact_lock(742001, 0)``), then the version is verified and the single active row
  (L3) is switched. The statement trigger on the active table takes ``F`` again (re-entrant), so
  the database enforces the lock even for other clients. While ``F`` is held exclusively no
  admission runs (each admission holds ``F`` shared until commit), so every intent records exactly
  one consistent version. Intents admitted earlier keep their recorded version and reserved
  amount; settlement prices them with that version (the composite foreign key keeps it alive).
  Activating a platform budget also updates the current-window platform counters' limits in the
  same transaction (``nexus_platform_limits_sync``, a definer trigger).
* **Rollback** is activating an earlier, retained version.
* **Unfreeze** calls ``nexus_unfreeze_counter`` (definer, EXECUTE for ``nexus_owner`` only), which
  locks in order and writes the ``gateway.budget_unfrozen`` audit row in the same transaction.

No audit rows are written for loading or activation (approved contract): the version rows record
``loaded_by``/``loaded_at`` and the active row records the latest ``activated_by``/``activated_at``.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nexus.core.migration_db import AsyncConnection
from nexus.modules.gateway.catalog import Catalog, catalog_from_rows
from nexus.modules.gateway.platform_budget import PlatformBudget

MIGRATION_ROLE: Final = "nexus_owner"
ACTIVATION_LOCK_TIMEOUT: Final = "5s"  # R6: mutation, activation, freeze
_F_LOCK: Final = (742001, 0)  # L1
EXAMPLE_PREFIX: Final = "example"


class OperatorConfigError(Exception):
    """The operation was refused or failed; nothing was changed. The message is safe to print."""


@dataclass(frozen=True, slots=True)
class LoadResult:
    version_id: str
    created: bool


@dataclass(frozen=True, slots=True)
class ActivationResult:
    version_id: str
    previous_version_id: str | None

    @property
    def changed(self) -> bool:
        return self.previous_version_id != self.version_id


# ------------------------------------------------------------------------------------ helpers


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _translate(exc: DBAPIError, action: str) -> OperatorConfigError:
    state = _sqlstate(exc)
    if state == "55P03":
        return OperatorConfigError(
            f"{action}: timed out waiting for in-flight admissions (lock_timeout "
            f"{ACTIVATION_LOCK_TIMEOUT}); nothing was changed"
        )
    if state == "42501":
        return OperatorConfigError(f"{action}: permission denied; nothing was changed")
    if state == "23514":
        return OperatorConfigError(f"{action}: a database constraint refused the data")
    if state == "NXG30":
        return OperatorConfigError(f"{action}: unknown budget counter")
    return OperatorConfigError(f"{action} failed ({state or type(exc).__name__}); nothing changed")


def refuse_example_version(version_id: str) -> None:
    """The shipped example files carry placeholder prices; they must never become a version."""
    if version_id.lower().startswith(EXAMPLE_PREFIX):
        raise OperatorConfigError(
            f"refusing: {version_id!r} is an example version id; copy the example, verify every "
            "value and give it a real version_id"
        )


async def require_migration_role(conn: AsyncConnection) -> None:
    role = await conn.scalar(text("SELECT current_user"))
    if role != MIGRATION_ROLE:
        raise OperatorConfigError(
            f"refusing: this command needs migration credentials ({MIGRATION_ROLE}), "
            f"connected as {role!r}"
        )


async def _set_activation_locks(conn: AsyncConnection) -> None:
    await conn.execute(
        text("SELECT set_config('lock_timeout', :t, true)"), {"t": ACTIVATION_LOCK_TIMEOUT}
    )
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": _F_LOCK[0], "k2": _F_LOCK[1]}
    )


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, str | bytes):
        loaded = json.loads(value)
        return dict(loaded)
    return dict(value)


# ----------------------------------------------------------------------------------- catalog


async def _catalog_rows(conn: AsyncConnection, version_id: str) -> list[dict[str, Any]]:
    result = await conn.execute(
        text(
            "SELECT deployment_id, alias, priority, provider, model, context_window, "
            "max_output_tokens, price_in_pusd, price_cached_in_pusd, price_out_pusd, "
            "capabilities, pinned_params FROM catalog_deployments WHERE version_id = :v "
            "ORDER BY deployment_id"
        ),
        {"v": version_id},
    )
    rows = []
    for row in result.mappings():
        item = dict(row)
        item["capabilities"] = _json(item["capabilities"])
        item["pinned_params"] = _json(item["pinned_params"])
        rows.append(item)
    return rows


async def verify_catalog_version(conn: AsyncConnection, version_id: str) -> Catalog:
    """Recompute a stored version's checksum from its rows; refuse a missing or altered version."""
    stored = await conn.scalar(
        text("SELECT checksum FROM catalog_versions WHERE version_id = :v"), {"v": version_id}
    )
    if stored is None:
        raise OperatorConfigError(f"catalog version {version_id!r} does not exist")
    rows = await _catalog_rows(conn, version_id)
    if not rows:
        raise OperatorConfigError(f"catalog version {version_id!r} has no deployments")
    catalog = catalog_from_rows(version_id, rows)
    if catalog.checksum() != bytes(stored):
        raise OperatorConfigError(
            f"catalog version {version_id!r} does not match its recorded checksum; "
            "refusing to use it"
        )
    return catalog


async def load_catalog(conn: AsyncConnection, catalog: Catalog) -> LoadResult:
    """Insert ``catalog`` as a new immutable version (one transaction). Does not activate it."""
    refuse_example_version(catalog.version_id)
    try:
        async with conn.begin():
            await require_migration_role(conn)
            existing = await conn.scalar(
                text("SELECT checksum FROM catalog_versions WHERE version_id = :v"),
                {"v": catalog.version_id},
            )
            if existing is not None:
                if bytes(existing) != catalog.checksum():
                    raise OperatorConfigError(
                        f"catalog version {catalog.version_id!r} already exists with different "
                        "content; versions are immutable, so choose a new version_id"
                    )
                await verify_catalog_version(conn, catalog.version_id)
                return LoadResult(catalog.version_id, created=False)
            await conn.execute(
                text("INSERT INTO catalog_versions (version_id, checksum) VALUES (:v, :c)"),
                {"v": catalog.version_id, "c": catalog.checksum()},
            )
            await conn.execute(
                text(
                    "INSERT INTO catalog_deployments (version_id, deployment_id, alias, priority, "
                    "provider, model, capabilities, pinned_params, context_window, "
                    "max_output_tokens, price_in_pusd, price_cached_in_pusd, price_out_pusd) "
                    "VALUES (:v, :deployment_id, :alias, :priority, :provider, :model, "
                    "CAST(:capabilities AS jsonb), CAST(:pinned_params AS jsonb), "
                    ":context_window, :max_output_tokens, :price_in_pusd, "
                    ":price_cached_in_pusd, :price_out_pusd)"
                ),
                [
                    {
                        **d.canonical(),
                        "v": catalog.version_id,
                        "capabilities": json.dumps(dict(d.capabilities), sort_keys=True),
                        "pinned_params": json.dumps(dict(d.pinned_params), sort_keys=True),
                    }
                    for d in catalog.deployments
                ],
            )
            await verify_catalog_version(conn, catalog.version_id)
    except DBAPIError as exc:
        raise _translate(exc, "catalog load") from None
    return LoadResult(catalog.version_id, created=True)


async def activate_catalog(conn: AsyncConnection, version_id: str) -> ActivationResult:
    """Make ``version_id`` the active catalog (also the rollback path). One transaction."""
    try:
        async with conn.begin():
            await require_migration_role(conn)
            await _set_activation_locks(conn)  # L1 F exclusive, before any other lock
            await verify_catalog_version(conn, version_id)
            previous = await conn.scalar(text("SELECT version_id FROM catalog_active WHERE id = 1"))
            if previous == version_id:
                return ActivationResult(version_id, previous)
            await conn.execute(
                text(
                    "INSERT INTO catalog_active (id, version_id) VALUES (1, :v) "
                    "ON CONFLICT (id) DO UPDATE SET version_id = EXCLUDED.version_id, "
                    "activated_at = clock_timestamp(), activated_by = current_user"
                ),
                {"v": version_id},
            )
    except DBAPIError as exc:
        raise _translate(exc, "catalog activation") from None
    return ActivationResult(version_id, previous)


# ---------------------------------------------------------------------------- platform budget


async def _platform_row(conn: AsyncConnection, version_id: str) -> PlatformBudget | None:
    row = (
        await conn.execute(
            text(
                "SELECT version_id, daily_limit_units, monthly_limit_units "
                "FROM platform_budget_versions WHERE version_id = :v"
            ),
            {"v": version_id},
        )
    ).first()
    if row is None:
        return None
    return PlatformBudget(row.version_id, int(row.daily_limit_units), int(row.monthly_limit_units))


async def load_platform_budget(conn: AsyncConnection, budget: PlatformBudget) -> LoadResult:
    """Insert ``budget`` as a new immutable version (one transaction). Does not activate it."""
    refuse_example_version(budget.version_id)
    try:
        async with conn.begin():
            await require_migration_role(conn)
            existing = await _platform_row(conn, budget.version_id)
            if existing is not None:
                if existing != budget:
                    raise OperatorConfigError(
                        f"platform budget version {budget.version_id!r} already exists with "
                        "different limits; versions are immutable, so choose a new version_id"
                    )
                return LoadResult(budget.version_id, created=False)
            await conn.execute(
                text(
                    "INSERT INTO platform_budget_versions "
                    "(version_id, daily_limit_units, monthly_limit_units) VALUES (:v, :d, :m)"
                ),
                {
                    "v": budget.version_id,
                    "d": budget.daily_limit_units,
                    "m": budget.monthly_limit_units,
                },
            )
    except DBAPIError as exc:
        raise _translate(exc, "platform budget load") from None
    return LoadResult(budget.version_id, created=True)


async def activate_platform_budget(conn: AsyncConnection, version_id: str) -> ActivationResult:
    """Make ``version_id`` the active platform budget; current-window platform counters take the
    new limits in the same transaction. Also the rollback path."""
    try:
        async with conn.begin():
            await require_migration_role(conn)
            await _set_activation_locks(conn)  # L1 F exclusive, before any other lock
            if await _platform_row(conn, version_id) is None:
                raise OperatorConfigError(f"platform budget version {version_id!r} does not exist")
            previous = await conn.scalar(
                text("SELECT version_id FROM platform_budget_active WHERE id = 1")
            )
            if previous == version_id:
                return ActivationResult(version_id, previous)
            await conn.execute(
                text(
                    "INSERT INTO platform_budget_active (id, version_id) VALUES (1, :v) "
                    "ON CONFLICT (id) DO UPDATE SET version_id = EXCLUDED.version_id, "
                    "activated_at = clock_timestamp(), activated_by = current_user"
                ),
                {"v": version_id},
            )
    except DBAPIError as exc:
        raise _translate(exc, "platform budget activation") from None
    return ActivationResult(version_id, previous)


# ----------------------------------------------------------------------------------- unfreeze


def counter_tenant(counter_key: str) -> uuid.UUID | None:
    """The tenant a counter key belongs to (``None`` for platform keys). Raises on a bad key."""
    kind, _, rest = counter_key.partition(":")
    if kind == "p" and rest:
        return None
    if kind in {"t", "k"} and rest:
        try:
            return uuid.UUID(rest.split(":", 1)[0])
        except ValueError:
            pass
    raise OperatorConfigError(f"not a budget counter key: {counter_key!r}")


async def unfreeze_counter(
    conn: AsyncConnection, counter_key: str, *, tenant_id: uuid.UUID | None, operator_id: uuid.UUID
) -> str:
    """Unfreeze one counter (D6). Tenant counters need their tenant; platform counters refuse one.

    Returns ``"unfrozen"`` or ``"not_frozen"``. The audit row is written by the database function
    in the same transaction.
    """
    owner = counter_tenant(counter_key)
    if owner is None and tenant_id is not None:
        raise OperatorConfigError("refusing: --tenant is not allowed for a platform counter")
    if owner is not None and tenant_id != owner:
        raise OperatorConfigError("refusing: --tenant must name the counter's own tenant")
    try:
        async with conn.begin():
            await require_migration_role(conn)
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"),
                {"t": str(tenant_id) if tenant_id else ""},
            )
            result = await conn.scalar(
                text("SELECT nexus_unfreeze_counter(:k, :op)"),
                {"k": counter_key, "op": operator_id},
            )
    except DBAPIError as exc:
        raise _translate(exc, "unfreeze") from None
    return str(result)
