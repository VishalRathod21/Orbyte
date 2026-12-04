"""Write-ahead purge intents (Milestone 4.1 final follow-up: deletion-ledger durability).

Every destructive purge is preceded by a **purge intent** that is written to the independent
deletion ledger, and read back, *before* anything is deleted. The database enforces the order:
the purge functions of migration 0028 refuse (SQLSTATE ``NXR05``) to delete, redact or record an
external deletion unless they are given an intent whose ``durable_at`` is set, and only
:meth:`IntentLedger.open` sets it, after the ledger object was verified.

Sequence for one intent (the database transaction is the caller's):

1. ``nexus_retention_intent_open``: eligibility and legal holds are checked by the database
   (nothing is opened when nothing is due); a row is inserted, not yet durable;
2. the intent record is written to ``events/<scope>/purge.intent/<class>-<intent id>.json`` in the
   ledger bucket and read back byte for byte. Any error here raises
   :class:`LedgerUnavailableError` and nothing is deleted (fail safe);
3. ``nexus_retention_intent_durable``: the row is marked durable;
4. the destructive work runs and commits (documents: in the same transaction; age-based classes:
   in their own bounded batches, each re-checking eligibility and holds).

An intent states that a purge was **authorised** (eligible and unheld at that moment), not that it
happened. Replay after a restore re-applies it through the same functions, so a legal hold present
in the restored database still wins. Intent records are idempotent to replay and duplicates are
harmless: re-purging what is already gone deletes nothing.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

from nexus.core.logging import get_logger
from nexus.core.storage import ObjectInfo
from nexus.core.tenancy import AsyncSession
from nexus.modules.retention import repository as repo

log = get_logger(__name__)

EVENTS_PREFIX: Final = "events"
PLATFORM: Final = "platform"
INTENT_KIND: Final = "purge.intent"

# Observation points, in order, for tests and diagnostics (see ``Boundary``).
INTENT_OPENED: Final = "intent_opened"
LEDGER_WRITTEN: Final = "ledger_written"
INTENT_DURABLE: Final = "intent_durable"

Boundary = Callable[[str], Awaitable[None]]


class LedgerStore(Protocol):
    async def put(
        self, key: str, data: bytes, *, content_type: str = ..., metadata: Any = ...
    ) -> ObjectInfo: ...

    async def get(self, key: str) -> bytes: ...

    async def head(self, key: str) -> ObjectInfo | None: ...

    async def list_keys(self, prefix: str) -> list[str]: ...


class LedgerWriteError(Exception):
    """An event could not be written and verified (it stays queued)."""


class LedgerUnavailableError(LedgerWriteError):
    """A purge intent could not be made durable: the purge must not delete anything."""


def iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def event_key(
    tenant_id: uuid.UUID | None, kind: str, record_id: uuid.UUID, data: dict[str, Any]
) -> str:
    scope = str(tenant_id) if tenant_id else PLATFORM
    if kind in {"purged", INTENT_KIND}:
        name = f"{data.get('data_class', 'unknown')}-{record_id}"
    else:
        name = str(record_id)
    return f"{EVENTS_PREFIX}/{scope}/{kind}/{name}.json"


def event_body(
    tenant_id: uuid.UUID | None, kind: str, record_id: uuid.UUID, at: Any, data: dict[str, Any]
) -> bytes:
    return json.dumps(
        {
            "v": 1, "tenant_id": str(tenant_id or PLATFORM), "kind": kind,
            "record_id": str(record_id), "at": iso(at),
            "data": {k: iso(v) for k, v in data.items()},
        },
        sort_keys=True,
    ).encode()  # fmt: skip


@dataclass(frozen=True, slots=True)
class Intent:
    id: uuid.UUID
    tenant_id: uuid.UUID | None
    data_class: str
    record_id: uuid.UUID | None
    payload: dict[str, Any]


async def _noop(_: str) -> None:
    return None


class IntentLedger:
    """Opens purge intents and makes them durable in the ledger bucket before any deletion."""

    def __init__(self, store: LedgerStore, *, boundary: Boundary | None = None) -> None:
        self.store = store
        self.boundary = boundary or _noop

    async def open(
        self, session: AsyncSession, data_class: str, record_id: uuid.UUID | None = None
    ) -> Intent | None:
        """Open, write, verify and mark durable; ``None`` when nothing is eligible.

        Raises :class:`LedgerUnavailableError` when the ledger write or its verification fails;
        the intent then stays non-durable and every destructive function refuses it."""
        opened = await repo.intent_open(session, data_class, record_id)
        if opened.get("status") != "open":
            return None
        tenant = opened.get("tenant_id")
        intent = Intent(
            id=uuid.UUID(str(opened["intent_id"])),
            tenant_id=uuid.UUID(str(tenant)) if tenant else None,
            data_class=data_class,
            record_id=record_id,
            payload=dict(opened.get("payload") or {}),
        )
        await self.boundary(INTENT_OPENED)
        data = {
            "data_class": data_class,
            "target_id": str(record_id) if record_id else None,
            "payload": intent.payload,
        }
        key = event_key(intent.tenant_id, INTENT_KIND, intent.id, data)
        body = event_body(intent.tenant_id, INTENT_KIND, intent.id, opened.get("created_at"), data)
        try:
            await self.store.put(key, body, content_type="application/json")
            stored = await self.store.get(key)
        except Exception as exc:
            log.warning("retention_intent_ledger_failed", error=type(exc).__name__)
            raise LedgerUnavailableError(key) from None
        if stored != body:  # read-after-write: the ledger holds exactly this record
            raise LedgerUnavailableError(key)
        await self.boundary(LEDGER_WRITTEN)
        await repo.intent_durable(session, intent.id)
        await self.boundary(INTENT_DURABLE)
        return intent
