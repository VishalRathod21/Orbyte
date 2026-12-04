"""Permanent purge of one deleted document (Milestone 4.1; ledger durability: final follow-up).

One transaction, on the purge role, in this order:

1. **Claim** (``nexus_retention_claim_document``): the schedule row is locked ``FOR UPDATE SKIP
   LOCKED`` (a duplicate delivery sees "busy" and does nothing) and the tenant's retention lock is
   held in shared mode, so no legal hold can be created until this transaction ends. Eligibility
   (deleted, the grace period over, not completed) and holds are checked by the database.
2. **Intent** (:class:`~nexus.modules.retention.intents.IntentLedger`): the purge intent (document
   id, deletion time and attribution, eligibility) is written to the independent ledger bucket and
   read back, then marked durable. If the ledger can't be written the attempt is recorded as
   failed (``ledger_unavailable``) and **nothing is deleted**.
3. **Vectors**: delete the document's points from every chunk collection, then count them again.
   Only a count of 0 is recorded as done.
4. **Bytes**: delete the original object, then ``HEAD`` it. Only "not found" is recorded as done.
5. **Finish** (``nexus_retention_finish_document``): delete the extracted text (chunks) and every
   derived row, tombstone the document, mark the schedule completed, append the purge record and an
   audit event, and queue the ``purged`` ledger event (outbox). The database refuses steps 3-5
   (``NXR05``) without a durable intent, and refuses to finish unless steps 3 and 4 are recorded.
6. **Commit**, then the task flushes the outbox (the ``purged`` confirmation; the intent already
   covers a restore).

A failure in step 2, 3 or 4 is recorded (attempts, error code, backoff) and committed together with
any step that did succeed; the document stays pending and is retried. A crash, SIGKILL or lost
database connection rolls the transaction back, which frees the row lock and the tenant lock at
once; every step is idempotent, so the next attempt writes a new intent and repeats them. Nothing
is recorded as a complete purge while any storage system still holds the document, and nothing is
deleted anywhere before the ledger holds the intent.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from nexus.core.logging import get_logger
from nexus.core.purge_db import PurgeDatabase, purge_context
from nexus.core.storage import ObjectInfo
from nexus.modules.retention import repository as repo
from nexus.modules.retention.intents import (
    Boundary,
    IntentLedger,
    LedgerStore,
    LedgerUnavailableError,
)

log = get_logger(__name__)


class VectorPurge(Protocol):
    async def delete_document(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> None: ...

    async def count_document_everywhere(
        self, tenant_id: uuid.UUID, document_id: uuid.UUID
    ) -> int: ...


class ObjectPurge(Protocol):
    async def delete(self, key: str) -> None: ...

    async def head(self, key: str) -> ObjectInfo | None: ...


class _StepFailedError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class PurgeOutcome:
    status: str  # purged | failed | busy | held | not_due | completed | not_scheduled | ...
    error_code: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class DocumentPurger:
    def __init__(
        self,
        db: PurgeDatabase,
        storage: ObjectPurge,
        vectors: VectorPurge | None,
        *,
        ledger: LedgerStore,
        process: str,
        boundary: Boundary | None = None,
    ) -> None:
        self.db = db
        self.storage = storage
        self.vectors = vectors
        self.process = process
        # Observation points for crash-injection tests (None in production).
        self._boundary = boundary
        self.intents = IntentLedger(ledger, boundary=boundary)

    async def _at(self, name: str) -> None:
        if self._boundary is not None:
            await self._boundary(name)

    async def purge(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> PurgeOutcome:
        await self.db.verify()
        async with self.db.scoped(purge_context(tenant_id)) as session:
            claim = await repo.claim_document(session, document_id)
            if not claim.claimed:
                return PurgeOutcome(claim.status)
            await self._at("claimed")
            try:
                intent = await self.intents.open(session, "document", document_id)
            except LedgerUnavailableError:
                # Fail safe: the ledger can't record the intent, so nothing is deleted anywhere.
                await repo.fail_document(session, document_id, "ledger_unavailable")
                log.warning("retention_document_purge_failed", error_code="ledger_unavailable",
                            attempts=claim.attempts + 1)  # fmt: skip
                return PurgeOutcome("failed", "ledger_unavailable")
            if intent is None:  # unreachable: the claim checked the same conditions
                return PurgeOutcome("not_eligible")
            try:
                if not claim.vectors_done:
                    await self._purge_vectors(tenant_id, document_id)
                    await self._at("vectors_deleted")
                    await repo.record_step(session, document_id, "vectors")
                if not claim.object_done:
                    await self._purge_object(claim.storage_key)
                    await self._at("object_deleted")
                    await repo.record_step(session, document_id, "object")
            except _StepFailedError as exc:
                await repo.fail_document(session, document_id, exc.code)
                log.warning("retention_document_purge_failed", error_code=exc.code,
                            attempts=claim.attempts + 1)  # fmt: skip
                return PurgeOutcome("failed", exc.code)
            details = await repo.finish_document(
                session, document_id, self.process,
                {"vectors_verified": True, "object_verified": True, "intent": str(intent.id)},
            )  # fmt: skip
            await self._at("finished")  # rows deleted, not yet committed
        await self._at("committed")
        log.info("retention_document_purged", chunks=details.get("chunks"))
        return PurgeOutcome("purged", details=details)

    async def _purge_vectors(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> None:
        if self.vectors is None:
            raise _StepFailedError("vector_store_unconfigured")
        try:
            await self.vectors.delete_document(tenant_id, document_id)
            remaining = await self.vectors.count_document_everywhere(tenant_id, document_id)
        except Exception as exc:
            log.warning("retention_vector_step_error", error=type(exc).__name__)
            raise _StepFailedError("vector_delete_failed") from None
        if remaining:
            raise _StepFailedError("vectors_remaining")

    async def _purge_object(self, key: str | None) -> None:
        if not key:  # unreachable: the column is NOT NULL
            raise _StepFailedError("object_key_missing")
        try:
            await self.storage.delete(key)
            still_there = await self.storage.head(key)
        except Exception as exc:
            log.warning("retention_object_step_error", error=type(exc).__name__)
            raise _StepFailedError("object_delete_failed") from None
        if still_there is not None:
            raise _StepFailedError("object_remaining")
