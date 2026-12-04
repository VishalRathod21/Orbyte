"""Human approval of tool calls with side effects (Phase 7, ADR-0046).

``approvals:decide`` (owners, admins, approvers) lists a workspace's approval requests and
approves or rejects them. A request shows exactly what would be executed (tool, server,
arguments) and why (the agent and the run's input). The person who started the run can never
decide its approvals: the service refuses it, and the database trigger refuses it again.

An approval resumes the run at the paused step with the time it had left; the approved call is
executed with the stored arguments, exactly once. A rejection resumes the run too: the model is
told the call was rejected. A request not decided before it expires ends the run as
``timed_out`` (``approval_expired``); expiry is applied whenever requests are listed or decided.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.security.principal import Principal
from nexus.core.tenancy import AsyncSession, TenantDatabase
from nexus.modules.agents import repository as runs
from nexus.modules.approvals import repository as repo
from nexus.modules.approvals.errors import (
    ApprovalAlreadyDecidedError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalResumeFailedError,
    SelfApprovalError,
    UserSessionRequiredError,
)
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta

log = get_logger(__name__)

MAX_LISTED: Final = 200
Resume = Callable[[Principal, uuid.UUID, uuid.UUID], Awaitable[None]]


async def expire_overdue(session: AsyncSession) -> int:
    """End this tenant's overdue requests and their runs (``timed_out``, ``approval_expired``)."""
    count = 0
    for approval_id, run_id in await repo.expired(session):
        await repo.end(session, approval_id, "expired")
        locked = await runs.lock_run(session, run_id)
        if locked is not None and locked.run.status == "awaiting_approval":
            await runs.set_status(session, run_id, "timed_out", error_code="approval_expired")
            await runs.add_event(
                session, run_id, "finished",
                {"status": "timed_out", "error_code": "approval_expired",
                 "steps": locked.run.step_count},
            )  # fmt: skip
            # Milestone 4 (A-1): the run ends here, so an earlier approved call's result text
            # leaves the approvals too, as when a run finishes or is cancelled (migration 0027).
            await repo.clear_results(session, run_id)
        count += 1
    return count


class ApprovalService:
    def __init__(self, db: TenantDatabase, audit: AuditService, *, resume: Resume) -> None:
        self.db = db
        self.audit = audit
        self._resume = resume

    @staticmethod
    def _user(principal: Principal) -> uuid.UUID:
        if principal.user_id is None:
            raise UserSessionRequiredError()
        return principal.user_id

    async def list(self, principal: Principal, *, status: str | None) -> list[repo.ApprovalRow]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            await expire_overdue(session)
            return await repo.list_requests(session, status=status, limit=MAX_LISTED)

    async def get(self, principal: Principal, approval_id: uuid.UUID) -> repo.ApprovalRow:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            await expire_overdue(session)
            row = await repo.get(session, approval_id)
        if row is None:
            raise ApprovalNotFoundError()
        return row

    async def decide(
        self, principal: Principal, approval_id: uuid.UUID, *, approved: bool,
        note: str | None, meta: RequestMeta,
    ) -> repo.ApprovalRow:  # fmt: skip
        user = self._user(principal)
        expired = self_decision = False
        async with self.db.scoped(principal.tenant_context()) as session:
            locked = await repo.lock(session, approval_id)
            if locked is None:
                raise ApprovalNotFoundError()
            if locked.status != "pending":
                raise ApprovalAlreadyDecidedError()
            if locked.expired:
                await expire_overdue(session)
                expired = True
            elif locked.requested_by == user:
                self_decision = True
            else:
                await repo.decide(session, approval_id, approved=approved, user=user, note=note)
                if not approved:
                    await repo.clear_arguments(session, approval_id, executed=False)
                await runs.add_event(
                    session, locked.run_id, "approval_decided",
                    {"approval_id": str(approval_id),
                     "decision": "approved" if approved else "rejected"},
                )  # fmt: skip
                if not await repo.resume_run(session, locked.run_id):
                    raise ApprovalAlreadyDecidedError("The run is no longer waiting")
                await self._record(session, principal, approval_id, "success", meta, approved)
        if self_decision:
            # Recorded in its own transaction: the refusal itself must leave a trace.
            await self.audit.record_independent(
                principal.tenant_context(), self._event(principal, approval_id, approved, "denied"),
                meta,
            )  # fmt: skip
            raise SelfApprovalError()
        if expired:
            raise ApprovalExpiredError()
        # After the commit: the run continues in the agent-worker.
        try:
            await self._resume(principal, locked.run_id, approval_id)
        except Exception as exc:
            log.error("approval_resume_enqueue_failed", exc_type=type(exc).__name__)
            raise ApprovalResumeFailedError() from None
        return await self.get(principal, approval_id)

    async def _record(  # noqa: PLR0917 - the event's parts
        self, session: Any, principal: Principal, approval_id: uuid.UUID, outcome: str,
        meta: RequestMeta, approved: bool,
    ) -> None:  # fmt: skip
        await self.audit.record(
            session, tenant_id=principal.tenant_id, meta=meta,
            event=self._event(principal, approval_id, approved, outcome),
        )  # fmt: skip

    @staticmethod
    def _event(
        principal: Principal, approval_id: uuid.UUID, approved: bool, outcome: str
    ) -> AuditEvent:
        return AuditEvent(
            "approval.approved" if approved else "approval.rejected", outcome,
            principal.actor_type.value, actor_id=principal.actor_id,
            session_id=principal.session_id, resource_type="approval_request",
            resource_id=str(approval_id),
            details={} if outcome == "success" else {"reason": "self_decision"},
        )  # fmt: skip
