"""Agent runs and membership (Milestone 4.1).

Agent tasks execute without a user (task context), so the run itself must stop when the member who
started it loses access:

* :func:`cancel_member_runs` runs inside the member-removal transaction: every unfinished run the
  member started in this workspace is cancelled (queued and awaiting-approval runs end now, their
  pending approval with them, so no later decision can resume them; running runs get a cancel
  request and stop before their next step, as with a user's cancel).
* :func:`creator_active` is checked by the runner before it starts or resumes a run: defence in
  depth against a task already in flight when the member was removed.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession
from nexus.modules.agents import repository as repo
from nexus.modules.approvals import repository as approvals_repo

_ACTIVE_RUNS_OF = text(
    "SELECT id FROM agent_runs WHERE tenant_id = nexus_ctx_tenant() AND created_by = :user "
    "AND status IN ('queued', 'running', 'awaiting_approval') ORDER BY id"
)
_CREATOR_ACTIVE = text(
    "SELECT EXISTS (SELECT 1 FROM agent_runs AS r JOIN memberships AS m "
    "ON m.tenant_id = r.tenant_id AND m.user_id = r.created_by "
    "WHERE r.tenant_id = nexus_ctx_tenant() AND r.id = :id AND m.status = 'active')"
)


async def cancel_member_runs(session: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    ended = requested = 0
    for (run_id,) in (await session.execute(_ACTIVE_RUNS_OF, {"user": user_id})).all():
        locked = await repo.lock_run(session, run_id)
        if locked is None or locked.run.finished:
            continue
        run = locked.run
        await repo.request_cancel(session, run_id)
        if run.status in ("queued", "awaiting_approval"):
            pending = await approvals_repo.pending_for_run(session, run_id)
            if pending is not None:
                await approvals_repo.end(session, pending, "cancelled")
            await repo.set_status(session, run_id, "cancelled")
            await repo.add_event(
                session, run_id, "finished",
                {"status": "cancelled", "error_code": None, "steps": run.step_count,
                 "reason": "creator_removed"},
            )  # fmt: skip
            await approvals_repo.clear_results(session, run_id)
            ended += 1
        else:
            requested += 1
    return {"cancelled": ended, "cancel_requested": requested}


async def creator_active(session: AsyncSession, run_id: uuid.UUID) -> bool:
    return bool((await session.execute(_CREATOR_ACTIVE, {"id": run_id})).scalar_one())
