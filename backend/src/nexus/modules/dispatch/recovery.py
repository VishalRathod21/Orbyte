"""The task reconciler: recovers database tasks whose broker message was lost (Milestone 5).

A stranded task is a durable row that should have a message making progress but doesn't: an agent
run ``queued`` or ``running`` with a stale heartbeat (this includes a lost approval resume: the
decide transaction already moved the run to ``running``), an evaluation run ``queued`` or
``running`` with no case scored for a while, a document ingestion ``pending`` or ``processing``
with no progress. Each pass:

1. **Resolve** (platform context): recovery rows whose target made progress are marked resolved.
2. **Scan** (platform context): at most ``batch`` candidates across workspaces (ids, kind and a
   state fingerprint; never content), oldest first, skipping targets in backoff.
3. **Decide** (one transaction in the candidate's workspace, purpose ``task.recovery``): lock the
   domain row, re-check its fingerprint (anything changed since the scan: skip), lock the
   recovery row (a racing reconciler waits here, then finds the backoff in force and skips), then:

   - **exhausted** (more counted attempts than allowed for this state, or for the target overall):
     the terminal transition with its event and audit record (run ``cancelled`` / ``failed``,
     evaluation ``cancelled`` / ``failed``, ingestion ``failed``; all ``recovery_exhausted``).
     For an agent run, a claimed tool call without an outcome is recorded ``unknown`` (M2.2):
     never re-sent, never relabelled ``refused`` or ``failed``;
   - **deferred** when the target queue has ready messages (the original may still be waiting:
     re-publishing would only add a duplicate) or no consumer (the worker is down): not counted;
   - otherwise the attempt is counted, the backoff set (doubling, capped), and for a stale
     ingestion the manual retry's ``processing -> pending`` transition applied.

4. **Publish after commit** through the original task, routing and idempotency key, so a
   re-publication and a late original share one leased lock and never run at the same time. A
   refused publish gives the attempt back (``publish_failed``); a crash between commit and
   publish leaves the attempt counted, and the next pass after the backoff publishes again.

The reconciler never sends a tool call, never decides or re-opens an approval, and never deletes
anything. A pass handles every candidate independently: one failure is logged and counted, and
the pass goes on.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.tenancy import (
    ActorType,
    AsyncSession,
    SystemPurpose,
    TenantContext,
    TenantDatabase,
)
from nexus.modules.agents import repository as agents_repo
from nexus.modules.approvals import repository as approvals_repo
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.dispatch import repository as repo
from nexus.modules.documents import repository as documents_repo
from nexus.modules.evaluations import repository as evals_repo

log = get_logger(__name__)

PLATFORM: Final = uuid.UUID(int=0)
EXHAUSTED: Final = "recovery_exhausted"
# Task names are a wire contract with queued messages (tests pin them to the task modules).
AGENT_RUN_TASK: Final = "nexus.tenant.agents.run"
AGENT_RESUME_TASK: Final = "nexus.tenant.agents.resume"
EVAL_RUN_TASK: Final = "nexus.tenant.evals.run"
EVAL_RECOVER_TASK: Final = "nexus.tenant.evals.recover"
INGEST_TASK: Final = "nexus.tenant.documents.ingest"


def platform_context() -> TenantContext:
    return TenantContext(
        PLATFORM, actor_type=ActorType.SYSTEM, purpose=SystemPurpose.SYSTEM_DISPATCH
    )


def recovery_context(tenant_id: uuid.UUID) -> TenantContext:
    return TenantContext(tenant_id, actor_type=ActorType.TASK, purpose=SystemPurpose.TASK_RECOVERY)


@dataclass(frozen=True, slots=True)
class Republish:
    task: str
    tenant_id: uuid.UUID
    idempotency_key: str | None
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class QueueDepth:
    messages: int  # ready (not yet delivered) messages
    consumers: int


Publish = Callable[[Republish], Awaitable[None]]
Backlog = Callable[[str], Awaitable[QueueDepth | None]]  # task name -> its queue's depth


@dataclass(frozen=True, slots=True)
class RecoveryPolicy:
    batch: int = 100
    agent_queued: int = 120
    agent_stale: int = 300
    eval_queued: int = 120
    eval_stale: int = 1800
    doc_pending: int = 600
    doc_stale: int = 900
    max_attempts: int = 5
    backoff: int = 60
    backoff_max: int = 1800
    max_total_attempts: int = 20

    def thresholds(self) -> dict[str, int]:
        return {
            "agent_queued": self.agent_queued, "agent_stale": self.agent_stale,
            "eval_queued": self.eval_queued, "eval_stale": self.eval_stale,
            "doc_pending": self.doc_pending, "doc_stale": self.doc_stale,
        }  # fmt: skip

    def delay(self, attempts: int) -> int:
        """Backoff before the next counted attempt: base * 2^(attempts-1), capped."""
        return int(min(self.backoff * (2 ** max(attempts - 1, 0)), self.backoff_max))

    @classmethod
    def from_settings(cls, settings: Any) -> RecoveryPolicy:
        return cls(
            batch=settings.task_recovery_batch,
            agent_queued=settings.task_recovery_agent_queued_seconds,
            agent_stale=settings.task_recovery_agent_stale_seconds,
            eval_queued=settings.task_recovery_eval_queued_seconds,
            eval_stale=settings.task_recovery_eval_stale_seconds,
            doc_pending=settings.task_recovery_doc_pending_seconds,
            doc_stale=settings.task_recovery_doc_stale_seconds,
            max_attempts=settings.task_recovery_max_attempts,
            backoff=settings.task_recovery_backoff_seconds,
            backoff_max=settings.task_recovery_backoff_max_seconds,
            max_total_attempts=settings.task_recovery_max_total_attempts,
        )


@dataclass(slots=True)
class RecoveryReport:
    resolved: int = 0
    candidates: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        return {"resolved": self.resolved, "candidates": self.candidates,
                "outcomes": dict(self.outcomes)}  # fmt: skip


@dataclass(frozen=True, slots=True)
class _Decision:
    outcome: str
    plan: Republish | None = None
    attempts: int = 0


class TaskReconciler:
    def __init__(
        self, db: TenantDatabase, *, publish: Publish, backlog: Backlog, policy: RecoveryPolicy,
        audit: AuditService | None = None,
    ) -> None:  # fmt: skip
        self.db = db
        self.publish = publish
        self.backlog = backlog
        self.policy = policy
        self.audit = audit or AuditService(db)

    async def run(self) -> RecoveryReport:
        report = RecoveryReport()
        async with self.db.scoped(platform_context()) as session:
            report.resolved = await repo.resolve(session)
        async with self.db.scoped(platform_context()) as session:
            candidates = await repo.scan(
                session, limit=self.policy.batch, thresholds=self.policy.thresholds()
            )
        report.candidates = len(candidates)
        depths: dict[str, QueueDepth | None] = {}
        for candidate in candidates:
            try:
                outcome = await self.handle(candidate, depths)
            except Exception as exc:  # one candidate never stops the pass
                log.error("task_recovery_error", kind=candidate.kind, exc_type=type(exc).__name__)
                outcome = "error"
            report.outcomes[f"{candidate.kind}:{outcome}"] += 1
        if report.candidates or report.resolved:
            log.info("task_recovery_pass", **report.as_dict())
        return report

    async def handle(
        self, candidate: repo.Candidate, depths: dict[str, QueueDepth | None] | None = None
    ) -> str:
        """Decide (and act on) one candidate; returns its outcome."""
        depths = {} if depths is None else depths
        async with self.db.scoped(recovery_context(candidate.tenant_id)) as session:
            decision = await self._decide(session, candidate, depths)
        if decision.plan is None:
            return decision.outcome
        try:
            await self.publish(decision.plan)
        except Exception as exc:
            log.warning("task_recovery_publish_failed", kind=candidate.kind,
                        exc_type=type(exc).__name__)  # fmt: skip
            async with self.db.scoped(recovery_context(candidate.tenant_id)) as session:
                await repo.publish_failed(
                    session, candidate.kind, candidate.target_id, candidate.fingerprint,
                    delay=self.policy.backoff,
                )  # fmt: skip
            return "publish_failed"
        await self._audit(candidate, "task.recovery_republished", "success",
                          {"task": decision.plan.task, "attempt": decision.attempts})  # fmt: skip
        log.info("task_recovery_republished", kind=candidate.kind, task=decision.plan.task,
                 attempt=decision.attempts)  # fmt: skip
        return decision.outcome

    async def _decide(  # noqa: PLR0911 - one outcome per decision
        self, session: AsyncSession, c: repo.Candidate, depths: dict[str, QueueDepth | None]
    ) -> _Decision:
        if not await repo.tenant_active(session):
            return _Decision("tenant_inactive")
        locked = await repo.lock_target(session, c.kind, c.target_id)
        if locked is None:
            return _Decision("gone")
        if await repo.state(session, c.kind, c.target_id) != c.fingerprint:
            return _Decision("changed")
        row = await repo.lock_recovery(session, c.kind, c.target_id, c.fingerprint)
        # Fresh: a different state, a resolved record, or a target stranded again after this
        # record's terminal outcome (a failed ingestion the user retried). Counting starts over.
        again = row.terminal_at is not None and c.since > row.terminal_at
        fresh = row.fingerprint != c.fingerprint or row.resolved_at is not None or again
        if not fresh and (row.terminal_at is not None or row.next_attempt_at > row.now):
            return _Decision("busy")  # another reconciler acted, or the backoff is in force
        attempts = 1 if fresh else row.attempts + 1
        total = (0 if row.terminal_at is not None else row.total_attempts) + 1
        if attempts > self.policy.max_attempts or total > self.policy.max_total_attempts:
            await self._terminal(session, c, locked)
            await repo.update_recovery(
                session, c.kind, c.target_id, fingerprint=c.fingerprint, attempts=attempts - 1,
                total=total - 1, delay=0, outcome="exhausted", counted=False, terminal=True,
            )  # fmt: skip
            log.warning("task_recovery_exhausted", kind=c.kind, attempts=attempts - 1)
            return _Decision("exhausted")
        plan = await self._plan(session, c, locked, total)
        depth = await self._depth(plan.task, depths)
        if depth is not None and (depth.messages > 0 or depth.consumers == 0):
            outcome = "deferred_backlog" if depth.messages > 0 else "deferred_no_consumer"
            await repo.update_recovery(
                session, c.kind, c.target_id, fingerprint=c.fingerprint,
                attempts=attempts - 1, total=total - 1, delay=self.policy.backoff,
                outcome=outcome, counted=False, deferred=True,
            )  # fmt: skip
            return _Decision(outcome)
        if c.kind == "doc_stale":
            # The manual retry's transition: processing -> pending; ``ingest`` resumes at the
            # checkpoint. Only that attempt may start it (expect_attempts below).
            await documents_repo.set_pending(session, c.target_id)
        await repo.update_recovery(
            session, c.kind, c.target_id, fingerprint=c.fingerprint, attempts=attempts,
            total=total, delay=self.policy.delay(attempts), outcome="republished", counted=True,
        )  # fmt: skip
        return _Decision("republished", plan, attempts)

    async def _depth(self, task: str, depths: dict[str, QueueDepth | None]) -> QueueDepth | None:
        if task not in depths:
            try:
                depths[task] = await self.backlog(task)
            except Exception as exc:  # unknown depth: no deferral (the publish decides)
                log.warning("task_recovery_backlog_unknown", exc_type=type(exc).__name__)
                depths[task] = None
        return depths[task]

    async def _plan(
        self, session: AsyncSession, c: repo.Candidate, locked: Any, total: int
    ) -> Republish:
        target = str(c.target_id)
        if c.kind == "agent_queued":
            return Republish(AGENT_RUN_TASK, c.tenant_id, f"run:{target}", {"run_id": target})
        if c.kind == "agent_stale":
            checkpoint = locked.checkpoint or {}
            approval = (checkpoint.get("state") or {}).get("awaiting_approval_id")
            if approval:
                approval_id = uuid.UUID(str(approval))
                status = await repo.approval_status(session, c.target_id, approval_id)
                if status in ("approved", "rejected"):
                    # A decided approval whose resume never ran: the decide transaction already
                    # moved the run to running. The runner applies the M2.2 rules on resume.
                    return Republish(AGENT_RESUME_TASK, c.tenant_id, f"resume:{approval_id}",
                                     {"run_id": target})  # fmt: skip
            return Republish(AGENT_RUN_TASK, c.tenant_id, f"run:{target}", {"run_id": target})
        if c.kind == "eval_queued":
            return Republish(EVAL_RUN_TASK, c.tenant_id, f"eval:{target}", {"run_id": target})
        if c.kind == "eval_stale":
            # The agent-worker computes the next unscored batch (it knows the batch size).
            return Republish(EVAL_RECOVER_TASK, c.tenant_id, f"eval-recover:{target}:{total}",
                             {"run_id": target})  # fmt: skip
        attempts = int(locked.attempts)
        return Republish(INGEST_TASK, c.tenant_id, None,
                         {"document_id": target, "expect_attempts": attempts})  # fmt: skip

    async def _terminal(self, session: AsyncSession, c: repo.Candidate, locked: Any) -> None:
        details: dict[str, Any] = {"kind": c.kind}
        if c.kind == "agent_queued":
            await agents_repo.set_status(session, c.target_id, "cancelled")
            await agents_repo.add_event(session, c.target_id, "finished",
                                        {"status": "cancelled", "error_code": EXHAUSTED,
                                         "steps": 0})  # fmt: skip
        elif c.kind == "agent_stale":
            pending = await approvals_repo.pending_for_run(session, c.target_id)
            if pending is not None:
                await approvals_repo.end(session, pending, "cancelled")
            unknown = []
            for approval_id, tool in await repo.unresolved_calls(session, c.target_id):
                # M2.2: claimed, no outcome: it may have run. Unknown, never re-sent.
                if await approvals_repo.record_outcome(session, approval_id, "unknown"):
                    unknown.append(str(approval_id))
                    await agents_repo.add_event(
                        session, c.target_id, "tool_outcome_unknown",
                        {"tool": tool, "reason": EXHAUSTED, "approval_id": str(approval_id)},
                    )  # fmt: skip
                    await self.audit.record(
                        session, tenant_id=c.tenant_id, meta=RequestMeta(),
                        event=AuditEvent(
                            "agent.tool_outcome_unknown", "failure", "task",
                            resource_type="approval_request", resource_id=str(approval_id),
                            details={"run_id": str(c.target_id), "tool": tool,
                                     "reason": EXHAUSTED},
                        ),
                    )  # fmt: skip
            steps = await agents_repo.finish_running(
                session, c.target_id, "failed", error_code=EXHAUSTED
            )
            await agents_repo.add_event(session, c.target_id, "finished",
                                        {"status": "failed", "error_code": EXHAUSTED,
                                         "steps": steps or 0})  # fmt: skip
            await approvals_repo.clear_results(session, c.target_id)
            details["unknown_outcomes"] = unknown
        elif c.kind == "eval_queued":
            await evals_repo.set_status(session, c.target_id, "cancelled")
        elif c.kind == "eval_stale":
            await evals_repo.set_status(session, c.target_id, "failed", error_code=EXHAUSTED)
        else:
            if c.kind == "doc_pending":
                await repo.pending_to_processing(session, c.target_id)
            await documents_repo.set_failed(session, c.target_id, error_code=EXHAUSTED)
        await self.audit.record(
            session, tenant_id=c.tenant_id, meta=RequestMeta(),
            event=AuditEvent("task.recovery_exhausted", "failure", "task",
                             resource_type=_RESOURCE[c.kind], resource_id=str(c.target_id),
                             details=details),
        )  # fmt: skip

    async def _audit(self, c: repo.Candidate, action: str, outcome: str,
                     details: dict[str, Any]) -> None:  # fmt: skip
        await self.audit.record_independent(
            recovery_context(c.tenant_id),
            AuditEvent(action, outcome, "task", resource_type=_RESOURCE[c.kind],
                       resource_id=str(c.target_id), details={"kind": c.kind, **details}),
            RequestMeta(),
        )  # fmt: skip


_RESOURCE: Final = {
    "agent_queued": "agent_run", "agent_stale": "agent_run", "eval_queued": "eval_run",
    "eval_stale": "eval_run", "doc_pending": "document", "doc_stale": "document",
}  # fmt: skip
