"""The deletion ledger: what a restored backup must forget again (Milestone 4.1, closure B).

A database backup taken at time T knows nothing of what was deleted, purged or revoked after T.
Restoring it would bring those records back. The ledger keeps those events **outside** the database
and outside the document bucket, in a **dedicated ledger bucket** with its own credentials (only
the retention-worker holds them; the document bucket's identity can't read or write it, and the
ledger identity can't touch documents):

    events/<tenant | platform>/<kind>/<record id>.json     one object per event

Kinds: ``document.deleted`` (original time, deleter ids, purge eligibility),
``conversation.deleted``, ``purged`` (data class + id), ``api_key.revoked``,
``membership.revoked`` and ``purge.intent`` (final follow-up: written **before** a purge deletes
anything; :mod:`nexus.modules.retention.intents`). Ids, times and cut-offs only, never content.

**Durability of purges.** No purge deletes anything before its ``purge.intent`` is in the
ledger and read back (the database refuses otherwise). The outbox below therefore only *confirms*
purges; a restore re-applies them from their intents even if the confirmation never left.

**Durability of the other events.** Every event is queued in ``retention_ledger_outbox`` by a
database trigger **in the same transaction** as the deletion, purge or revocation, so it commits
exactly when the deletion does. :class:`LedgerWriter` drains the outbox (every minute by beat,
and right after each purge): it locks a batch (``FOR UPDATE SKIP LOCKED``: concurrent workers
take disjoint rows), writes each object, reads it back, and only then deletes the rows in the same
transaction. A failed write or a crash leaves the rows queued; rewriting an object is idempotent
(same key, same content).

**Replay** (:class:`LedgerReplayer`) runs after a restore and before the API serves traffic
(deploy/backup/README.md): documents and conversations deleted after the backup are deleted again;
documents purged after it are made due at once (the following sweep purges rows, bytes and vectors
again; a legal hold still wins); purge intents are re-applied (a document intent re-deletes and
makes the document due; an age-based intent re-runs its batches with the cut-off it recorded, so a
retention period shortened after the backup still applies; holds in the restored database still
win); erased users are erased again; API keys revoked after it are revoked again; every session
of every workspace is revoked (users sign in again). Memberships removed after the backup can't be
removed by the purge role (actorless removals are refused by the database, migration 0007): replay
lists them for the operator.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy.exc import DBAPIError

from nexus.core.logging import get_logger
from nexus.core.purge_db import PurgeDatabase, platform_context, purge_context
from nexus.modules.retention import repository as repo
from nexus.modules.retention.erasure import ErasureRefusedError, UserEraser
from nexus.modules.retention.intents import (
    EVENTS_PREFIX,
    INTENT_KIND,
    PLATFORM,
    LedgerStore,
    LedgerWriteError,
    event_body,
    event_key,
)

__all__ = [
    "EVENTS_PREFIX", "PLATFORM", "LedgerReplayer", "LedgerStore", "LedgerWriteError",
    "LedgerWriter", "ReplayReport", "event_key",
]  # fmt: skip

log = get_logger(__name__)

_BATCH: Final = 500
_REPLAY_BATCHES: Final = 1000
_KINDS: Final = frozenset(
    {"document.deleted", "conversation.deleted", "purged", "api_key.revoked",
     "membership.revoked", INTENT_KIND}
)  # fmt: skip
_AGE_CLASSES: Final[dict[str, Callable[..., Awaitable[int]]]] = {
    "conversation": repo.purge_conversations,
    "agent_run": repo.purge_agent_runs,
    "eval_answers": repo.redact_eval_answers,
    "audit": repo.purge_audit,
}


@dataclass(slots=True)
class ReplayReport:
    tenants: int = 0
    events: int = 0
    sessions_revoked: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)
    operator_actions: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenants": self.tenants, "events": self.events,
            "sessions_revoked": self.sessions_revoked, "outcomes": dict(self.outcomes),
            "operator_actions": self.operator_actions,
        }  # fmt: skip


class LedgerWriter:
    """Drains the outbox into the ledger bucket (write, verify, then dequeue)."""

    def __init__(self, db: PurgeDatabase, store: LedgerStore) -> None:
        self.db = db
        self.store = store

    async def flush(self, *, max_batches: int = 50) -> int:
        await self.db.verify()
        written = 0
        for _ in range(max_batches):
            async with self.db.scoped(platform_context()) as session:
                rows = await repo.outbox_claim(session, _BATCH)
                if not rows:
                    break
                for row in rows:
                    body = event_body(row.tenant_id, row.kind, row.record_id, row.at, row.data)
                    key = event_key(row.tenant_id, row.kind, row.record_id, row.data)
                    await self.store.put(key, body, content_type="application/json")
                    if await self.store.head(key) is None:  # read-after-write check
                        raise LedgerWriteError(key)
                await repo.outbox_done(session, [row.id for row in rows])
            written += len(rows)
            if len(rows) < _BATCH:
                break
        if written:
            log.info("retention_ledger_flushed", events=written)
        return written


class LedgerReplayer:
    def __init__(self, db: PurgeDatabase, store: LedgerStore, *, process: str) -> None:
        self.db = db
        self.store = store
        self.process = process
        self.eraser = UserEraser(db, ledger=store, process=process)

    async def replay(self, *, since: datetime | None = None) -> ReplayReport:
        """Re-apply every ledger event at/after ``since`` (the backup's time), then end every
        session. Run before the API serves traffic."""
        await self.db.verify()
        report = ReplayReport()
        by_scope: dict[uuid.UUID | None, list[dict[str, Any]]] = {}
        for key in await self.store.list_keys(f"{EVENTS_PREFIX}/"):
            event = json.loads(await self.store.get(key))
            if event.get("v") != 1 or event.get("kind") not in _KINDS:
                report.outcomes["skipped_unknown"] += 1
                continue
            if since is not None and datetime.fromisoformat(event["at"]) < since:
                continue
            scope = None if event["tenant_id"] == PLATFORM else uuid.UUID(event["tenant_id"])
            by_scope.setdefault(scope, []).append(event)
        # Workspaces first (deletions before purges and intents), then the platform scope.
        for scope, events in sorted(by_scope.items(), key=lambda kv: kv[0] is None):
            report.tenants += 1
            events.sort(key=lambda e: (e["kind"] in {"purged", INTENT_KIND}, e["at"]))
            for event in events:
                report.events += 1
                try:
                    outcome = await self._apply(scope, event, report)
                except DBAPIError as exc:
                    # One event the database refuses must not stop the others: it is reported
                    # for the operator (class and SQLSTATE only), and replay continues.
                    state = str(getattr(exc.orig, "sqlstate", "") or "unknown")
                    outcome = f"refused_{state}"
                    report.operator_actions.append(
                        {"action": "inspect_event", "kind": str(event["kind"]),
                         "tenant_id": str(scope or PLATFORM), "record_id": str(event["record_id"]),
                         "sqlstate": state}
                    )  # fmt: skip
                report.outcomes[f"{event['kind']}:{outcome}"] += 1
        # Every session of every workspace ends: a session revoked after the backup can't return.
        async with self.db.scoped(platform_context()) as session:
            tenants = await repo.tenants(session)
        for tenant_id in tenants:
            async with self.db.scoped(purge_context(tenant_id)) as session:
                report.sessions_revoked += await repo.revoke_sessions(session)
        log.info("retention_ledger_replayed", **report.as_dict())
        return report

    async def _apply(  # noqa: PLR0911 - one outcome per event kind
        self, tenant_id: uuid.UUID | None, event: dict[str, Any], report: ReplayReport
    ) -> str:
        record = uuid.UUID(event["record_id"])
        data = event.get("data") or {}
        if event["kind"] == INTENT_KIND:
            return await self._apply_intent(tenant_id, record, data, report)
        if tenant_id is None:
            if data.get("data_class") != "user":
                return "skipped_unknown"
            try:
                return str((await self.eraser.erase(record))["status"])
            except ErasureRefusedError as exc:
                report.operator_actions.append(
                    {"action": "remove_memberships_then_replay", "user_id": str(record),
                     "reason": exc.code}
                )  # fmt: skip
                return f"refused_{exc.code}"
        if event["kind"] == "membership.revoked":
            # The purge role can't remove a member (actorless removals are refused): the operator
            # removes them again through the normal member removal.
            report.operator_actions.append(
                {"action": "remove_member", "tenant_id": str(tenant_id),
                 "membership_id": str(record), "user_id": str(data.get("user_id"))}
            )  # fmt: skip
            return "operator_action"
        async with self.db.scoped(purge_context(tenant_id)) as session:
            if event["kind"] == "document.deleted":
                return await repo.reapply_document_deletion(
                    session, record,
                    deleted_at=datetime.fromisoformat(event["at"]),
                    by_type=data.get("deleted_by_type"),
                    by_user=_uuid(data.get("deleted_by_user_id")),
                    by_key=_uuid(data.get("deleted_by_api_key_id")),
                    eligible_at=_time(data.get("eligible_at")),
                )  # fmt: skip
            if event["kind"] == "conversation.deleted":
                return await repo.reapply_conversation_deletion(session, record)
            if event["kind"] == "api_key.revoked":
                return await repo.reapply_api_key_revocation(session, record)
            if data.get("data_class") == "document":
                return await repo.reapply_document_purge(session, record)
            if data.get("data_class") == "conversation":
                return await repo.reapply_conversation_deletion(session, record)
            return "expires_by_age"  # agent runs: the restored row's age expires it again

    async def _apply_intent(
        self, tenant_id: uuid.UUID | None, intent_id: uuid.UUID, data: dict[str, Any],
        report: ReplayReport,
    ) -> str:  # fmt: skip
        data_class = str(data.get("data_class"))
        payload = dict(data.get("payload") or {})
        target = _uuid(data.get("target_id"))
        if data_class == "user" and tenant_id is None and target is not None:
            try:
                return str((await self.eraser.erase(target))["status"])
            except ErasureRefusedError as exc:
                report.operator_actions.append(
                    {"action": "remove_memberships_then_replay", "user_id": str(target),
                     "reason": exc.code}
                )  # fmt: skip
                return f"refused_{exc.code}"
        if data_class == "document" and tenant_id is not None and target is not None:
            async with self.db.scoped(purge_context(tenant_id)) as session:
                await repo.reapply_document_deletion(
                    session, target,
                    deleted_at=datetime.fromisoformat(str(payload["deleted_at"])),
                    by_type=payload.get("deleted_by_type"),
                    by_user=_uuid(payload.get("deleted_by_user_id")),
                    by_key=_uuid(payload.get("deleted_by_api_key_id")),
                    eligible_at=_time(payload.get("eligible_at")),
                )  # fmt: skip
                return await repo.reapply_document_purge(session, target)
        call = _AGE_CLASSES.get(data_class)
        if call is None or (tenant_id is None and data_class != "audit"):
            return "skipped_unknown"
        ctx = platform_context() if tenant_id is None else purge_context(tenant_id)
        async with self.db.scoped(ctx) as session:
            await repo.intent_restore(session, intent_id, data_class, payload)
        total = 0
        for _ in range(_REPLAY_BATCHES):
            async with self.db.scoped(ctx) as session:
                n = await call(session, intent_id, _BATCH, self.process)
            total += n
            if n < _BATCH:
                break
        report.outcomes[f"{INTENT_KIND}:{data_class}:records"] += total
        return "reapplied"


def _uuid(value: Any) -> uuid.UUID | None:
    return uuid.UUID(str(value)) if value else None


def _time(value: Any) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None
