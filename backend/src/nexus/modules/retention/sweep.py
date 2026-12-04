"""The retention sweep (Milestone 4.1): one pass over every workspace and the platform scope.

Per workspace, each step in its own bounded transaction on the purge role:

1. **Reconcile the document schedule**: deleted documents without a schedule row get one (documents
   deleted before migration 0028, or any anomaly), with a full grace period from now.
2. **Publish due document purges**: one ``purge_document`` task per due, unheld document. The
   schedule table is the queue of record: a lost or failed message is published again by the next
   sweep, and a duplicate is harmless (the purge claims its row ``FOR UPDATE SKIP LOCKED``). Without
   a publisher (CLI), the purges run inline.
3. **Conversations** (90 days without activity), **agent runs** (90 days after they finished),
   **evaluation answers** (redacted after 30 days), **audit rows** (365 days): in batches, by the
   workspace's effective policy, never under a legal hold. Each class first writes one purge
   intent (its cut-off times) to the independent deletion ledger and reads it back; only then do
   its batches run, each re-checking eligibility and holds against that intent (final follow-up;
   the database refuses a batch without a durable intent). Ledger down: the class is skipped and
   reported, nothing is deleted.

Then the platform scope: tenant-less audit rows past 365 days, and failed sign-ins written before
0028 whose plaintext e-mail is replaced by its keyed pseudonym.

A failure in one workspace or step is logged and reported; the others continue.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from nexus.core.logging import get_logger
from nexus.core.purge_db import PurgeDatabase, platform_context, purge_context
from nexus.modules.retention import repository as repo
from nexus.modules.retention.intents import Boundary, IntentLedger, LedgerStore
from nexus.modules.retention.policy import email_pseudonym
from nexus.modules.retention.purger import DocumentPurger

log = get_logger(__name__)

Publish = Callable[[uuid.UUID, uuid.UUID], Awaitable[None]]
# Batches per class and workspace in one sweep, so one sweep is bounded however large the backlog.
_MAX_BATCHES = 20


@dataclass(slots=True)
class SweepReport:
    tenants: int = 0
    scheduled: int = 0
    documents_published: int = 0
    documents: dict[str, int] = field(default_factory=dict)
    conversations: int = 0
    agent_runs: int = 0
    eval_answers: int = 0
    audit_rows: int = 0
    failed_login_emails: int = 0
    errors: list[str] = field(default_factory=list)
    reports: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenants": self.tenants, "scheduled": self.scheduled,
            "documents_published": self.documents_published, "documents": self.documents,
            "conversations": self.conversations, "agent_runs": self.agent_runs,
            "eval_answers": self.eval_answers, "audit_rows": self.audit_rows,
            "failed_login_emails": self.failed_login_emails, "errors": self.errors,
        }  # fmt: skip


class RetentionSweeper:
    def __init__(
        self,
        db: PurgeDatabase,
        *,
        ledger: LedgerStore,
        process: str,
        batch_size: int,
        csrf_secret: str,
        publish: Publish | None = None,
        purger: DocumentPurger | None = None,
        boundary: Boundary | None = None,
    ) -> None:
        if publish is None and purger is None:
            raise ValueError("the sweep needs a publisher or an inline purger")
        self.db = db
        self.process = process
        self.batch = batch_size
        self.csrf_secret = csrf_secret
        self.publish = publish
        self.purger = purger
        self.intents = IntentLedger(ledger, boundary=boundary)
        self._boundary = boundary

    async def report(self) -> dict[str, Any]:
        """Dry run: what each workspace has scheduled and due, changing nothing."""
        await self.db.verify()
        async with self.db.scoped(platform_context()) as session:
            tenants = await repo.tenants(session)
        out: dict[str, Any] = {}
        for tenant_id in tenants:
            async with self.db.scoped(purge_context(tenant_id)) as session:
                out[str(tenant_id)] = await repo.report(session)
        return out

    async def sweep(self, *, tenant: uuid.UUID | None = None) -> SweepReport:
        await self.db.verify()
        result = SweepReport()
        async with self.db.scoped(platform_context()) as session:
            tenants = await repo.tenants(session)
        if tenant is not None:
            tenants = [t for t in tenants if t == tenant]
        for tenant_id in tenants:
            result.tenants += 1
            await self._tenant(tenant_id, result)
        if tenant is None:
            await self._platform(result)
        log.info("retention_sweep_finished", **result.as_dict())
        return result

    async def _step(
        self, result: SweepReport, name: str, call: Callable[[], Awaitable[int]]
    ) -> int:
        try:
            return await call()
        except Exception as exc:  # one failing step must not stop the sweep
            # The class and SQLSTATE only: a database message can quote row values.
            state = getattr(getattr(exc, "orig", None), "sqlstate", None)
            log.error("retention_step_failed", step=name, error=type(exc).__name__, sqlstate=state)
            result.errors.append(f"{name}:{type(exc).__name__}:{state}")
            return 0

    async def _tenant(self, tenant_id: uuid.UUID, result: SweepReport) -> None:
        ctx = purge_context(tenant_id)

        async def schedule() -> int:
            async with self.db.scoped(ctx) as session:
                return await repo.schedule_missing(session, self.batch)

        result.scheduled += await self._step(result, f"{tenant_id}:schedule", schedule)

        async def documents() -> int:
            async with self.db.scoped(ctx) as session:
                due = await repo.due_documents(session, self.batch)
            for document_id in due:
                if self.publish is not None:
                    await self.publish(tenant_id, document_id)
                    result.documents_published += 1
                else:
                    assert self.purger is not None  # noqa: S101 - checked in __init__
                    outcome = await self.purger.purge(tenant_id, document_id)
                    result.documents[outcome.status] = result.documents.get(outcome.status, 0) + 1
            return len(due)

        await self._step(result, f"{tenant_id}:documents", documents)

        for name, data_class, call, attr in (
            ("conversations", "conversation", repo.purge_conversations, "conversations"),
            ("agent_runs", "agent_run", repo.purge_agent_runs, "agent_runs"),
            ("eval_answers", "eval_answers", repo.redact_eval_answers, "eval_answers"),
            ("audit", "audit", repo.purge_audit, "audit_rows"),
        ):
            count = await self._step(
                result, f"{tenant_id}:{name}",
                functools.partial(self._batches, ctx, data_class, call),
            )  # fmt: skip
            setattr(result, attr, getattr(result, attr) + count)

    async def _batches(self, ctx: Any, data_class: str, call: Callable[..., Awaitable[int]]) -> int:
        # The intent is durable in the ledger (committed) before the first batch deletes anything.
        async with self.db.scoped(ctx) as session:
            intent = await self.intents.open(session, data_class)
        if intent is None:
            return 0
        if self._boundary is not None:
            await self._boundary("intent_committed")
        return await self.run_intent(ctx, intent.id, call)

    async def run_intent(
        self, ctx: Any, intent: uuid.UUID, call: Callable[..., Awaitable[int]]
    ) -> int:
        """Bounded batches under one durable intent (also used by ledger replay)."""
        total = 0
        for _ in range(_MAX_BATCHES):
            async with self.db.scoped(ctx) as session:
                n = await call(session, intent, self.batch, self.process)
            total += n
            if self._boundary is not None:
                await self._boundary("batch_committed")
            if n < self.batch:
                break
        return total

    async def _platform(self, result: SweepReport) -> None:
        ctx = platform_context()
        result.audit_rows += await self._step(
            result, "platform:audit",
            functools.partial(self._batches, ctx, "audit", repo.purge_audit),
        )  # fmt: skip

        async def failed_logins() -> int:
            total = 0
            for _ in range(_MAX_BATCHES):
                async with self.db.scoped(ctx) as session:
                    rows = await repo.failed_login_batch(session, self.batch)
                    hashed = [
                        (i, email_pseudonym(email, self.csrf_secret) if email else None)
                        for i, email in rows
                    ]
                    n = await repo.pseudonymise_failed_logins(session, hashed, self.process)
                total += n
                if len(rows) < self.batch:
                    break
            return total

        result.failed_login_emails += await self._step(
            result, "platform:failed_logins", failed_logins
        )
