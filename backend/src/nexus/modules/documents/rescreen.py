"""Re-screening already ingested documents under the approved G3.5 trust policy (ADR-0039).

The screening rules improve over time; a document screened by an older version is screened again
from its stored chunks (PostgreSQL is canonical: nothing is read from object storage and no text,
chunk or offset changes). :func:`decide` is the whole policy, one branch per row of the approved
transition matrix; :func:`rescreen_document` applies it to one document:

1. **Skip** (one short transaction): a deleted, not ready or already current document (its latest
   screening record has the current version) does nothing: no history row, no change. A repeated
   or resumed run therefore only screens what is left.
2. **Screen** the canonical text rebuilt from the stored chunks, off the event loop and outside any
   transaction (seconds for a large document), so no lock is held across documents or while
   screening.
3. **Apply** (one transaction, trust row locked): re-check that nothing changed meanwhile, then
   append the history record and, when the policy says so, make trust stricter (with that record
   as the level's basis; the first screening on the trust row never changes) and audit it.

Only ever stricter: clean may become flagged, an approved document may be marked for re-review,
nothing is cleared, approved or un-quarantined automatically. The database guard (migration 0017)
enforces the same rules independently. Logs and audit details hold counts and levels only.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Final, Literal

from nexus.core.logging import get_logger
from nexus.core.tenancy import AsyncSession
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.documents import repository as repo
from nexus.modules.documents.ingestion import canonical_text
from nexus.modules.documents.screening import (
    SCREENING_VERSION,
    DocumentScreening,
    screen_document,
)

log = get_logger(__name__)

Transaction = Callable[[], AbstractAsyncContextManager[AsyncSession]]
Outcome = Literal[
    "unchanged", "skipped_deleted", "skipped_not_ready", "screened", "flagged", "review_required",
    "inserted",
]  # fmt: skip
# Documents screened per re-screen task (one page; the next page is a new task).
PAGE_SIZE: Final = 25


@dataclass(frozen=True, slots=True)
class Decision:
    """What one re-screen does to a document's trust (the history record is always written)."""

    trust_after: str
    review_required_after: bool
    insert: bool = False  # no trust row yet: create it from this screening
    update: bool = False  # change the trust row (stricter only)
    audit: bool = False  # a change of trust or a new re-review: audited


def new_findings(record: repo.TrustRecord, screening: DocumentScreening) -> bool:
    """Findings the screening behind the current (approved) level did not contain.

    More instruction-like sentences, more flagged chunks, or a flagged chunk the earlier screening
    did not flag. Records written before chunk positions were kept (G3.5) compare counts only.
    """
    if screening.instruction_findings > record.instruction_findings:
        return True
    if screening.flagged_chunks > record.flagged_chunks:
        return True
    if record.flagged_chunk_indexes is None:
        return False
    return bool(set(screening.flagged_chunk_indexes) - set(record.flagged_chunk_indexes))


def decide(record: repo.TrustRecord | None, screening: DocumentScreening) -> Decision:
    """The approved policy (matrix rows T03-T12 and T24): never looser, never an approval."""
    found = screening.flagged
    if record is None:  # T03, T04: screened for the first time
        level = screening.trust_level
        return Decision(level, False, insert=True, audit=found)
    level, required = record.trust_level, record.review_required
    if level == "clean":  # T05, T06: clean may automatically become flagged
        return (
            Decision("flagged", False, update=True, audit=True) if found else Decision(level, False)
        )
    if level == "approved":  # T09, T10, T11
        if found and not required and new_findings(record, screening):
            return Decision("approved", True, update=True, audit=True)
        return Decision("approved", required)
    # flagged (T07, T08/T24: never cleared) and quarantined (T12): history only.
    return Decision(level, False)


async def rescreen_document(  # noqa: PLR0911 - one return per outcome
    document_id: uuid.UUID,
    transaction: Transaction,
    audit: AuditService,
    tenant_id: uuid.UUID,
) -> Outcome:
    """Re-screen one document of the transaction's tenant (see the module docstring)."""
    async with transaction() as session:
        if await repo.get(session, document_id) is None:
            return "skipped_deleted"
        state = await repo.lock_ingestion(session, document_id)
        if state is None or state.status != "ready":
            return "skipped_not_ready"
        if await _current_version(session, document_id) == SCREENING_VERSION:
            return "unchanged"  # T13
        rows = await repo.stored_chunks(session, document_id)
    screening = await asyncio.to_thread(
        screen_document, canonical_text(rows), [r.content for r in rows]
    )
    async with transaction() as session:
        if await repo.get(session, document_id) is None:
            return "skipped_deleted"  # deleted while screening (T25)
        record = await repo.lock_trust_record(session, document_id)
        if await _current_version(session, document_id) == SCREENING_VERSION:
            return "unchanged"  # a concurrent run finished it first
        decision = decide(record, screening)
        await _apply(session, document_id, record, screening, decision)
        if decision.audit:
            await audit.record(
                session,
                tenant_id=tenant_id,
                meta=RequestMeta(),
                event=AuditEvent(
                    "document.trust_rescreened",
                    "success",
                    "task",
                    resource_type="document",
                    resource_id=str(document_id),
                    details={
                        "previous": record.trust_level if record else repo.UNSCREENED,
                        "new": decision.trust_after,
                        "review_required": decision.review_required_after,
                        "screening_version": screening.version,
                        "instruction_findings": screening.instruction_findings,
                        "flagged_chunks": screening.flagged_chunks,
                    },
                ),
            )
    if decision.insert:
        return "inserted"
    if decision.update:
        return "flagged" if decision.trust_after == "flagged" else "review_required"
    return "screened"


async def _current_version(session: AsyncSession, document_id: uuid.UUID) -> str | None:
    """The version of the latest screening: its history record, else its trust row (pre-0017)."""
    latest = await repo.latest_history_version(session, document_id)
    if latest is not None:
        return latest
    record = await repo.lock_trust_record(session, document_id)
    return record.screening_version if record else None


async def _apply(
    session: AsyncSession,
    document_id: uuid.UUID,
    record: repo.TrustRecord | None,
    screening: DocumentScreening,
    decision: Decision,
) -> None:
    sc = screening
    if decision.insert:
        # First screened by this re-screen: the trust row records it as its first screening.
        await repo.insert_trust(
            session,
            document_id,
            trust_level=decision.trust_after,
            screening_version=sc.version,
            screened_by="rescreen",
            instruction_findings=sc.instruction_findings,
            flagged_chunks=sc.flagged_chunks,
            superseded=sc.superseded,
            flagged_chunk_indexes=sc.flagged_chunk_indexes,
        )
    history_id = await repo.insert_history(
        session,
        document_id,
        screening_version=sc.version,
        screened_by="rescreen",
        instruction_findings=sc.instruction_findings,
        flagged_chunks=sc.flagged_chunks,
        superseded=sc.superseded,
        flagged_chunk_indexes=sc.flagged_chunk_indexes,
        trust_before=record.trust_level if record else None,
        trust_after=decision.trust_after,
        review_required_after=decision.review_required_after,
    )
    if decision.update:
        assert record is not None  # noqa: S101 - update implies an existing row
        # The first screening stays as it was; the new record becomes the level's basis.
        if not await repo.rescreen_trust(
            session,
            document_id,
            expected=record.trust_level,
            trust_level=decision.trust_after,
            review_required=decision.review_required_after,
            basis_history_id=history_id,
        ):
            raise RuntimeError("trust changed while locked")  # unreachable: the row is locked
    if decision.audit:
        log.warning(
            "document_rescreen_stricter",
            previous=record.trust_level if record else repo.UNSCREENED,
            new=decision.trust_after,
            review_required=decision.review_required_after,
            instruction_findings=screening.instruction_findings,
        )
