"""Evaluations: datasets, runs and results (Phase 8, ADR-0047).

``evals:write`` (owners, admins, developers) creates datasets and starts or cancels runs;
``evals:read`` reads them. User sessions only. A run is executed by a tenant task
(``task.evaluation``) on the agent-worker, never in the request, and uses only local,
standard-tier models. One active run per workspace.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantDatabase
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.evaluations import repository as repo
from nexus.modules.evaluations.errors import (
    DatasetNameTakenError,
    DatasetNotFoundError,
    EvaluationEnqueueFailedError,
    EvaluationModelUnavailableError,
    EvaluationRunActiveError,
    EvaluationRunNotFoundError,
    EvaluationsUnavailableError,
    UserSessionRequiredError,
)
from nexus.modules.evaluations.scoring import Expectation
from nexus.modules.gateway.service import GatewayService

log = get_logger(__name__)
MAX_ACTIVE_RUNS: Final = 1
Dispatch = Callable[[Principal, uuid.UUID], Awaitable[None]]


class EvaluationService:
    def __init__(
        self,
        db: TenantDatabase,
        audit: AuditService,
        gateway: GatewayService | None,
        *,
        dispatch: Dispatch,
        retrieval_available: bool,
        default_model: str | None,
    ) -> None:
        self.db = db
        self.audit = audit
        self.gateway = gateway
        self._dispatch = dispatch
        self.retrieval_available = retrieval_available
        self.default_model = default_model

    @staticmethod
    def _user(principal: Principal) -> uuid.UUID:
        if principal.user_id is None:
            raise UserSessionRequiredError()
        return principal.user_id

    async def _audit(  # noqa: PLR0917 - the event's parts
        self, session: Any, principal: Principal, action: str, resource: tuple[str, uuid.UUID],
        meta: RequestMeta, details: dict[str, Any],
    ) -> None:  # fmt: skip
        await self.audit.record(
            session, tenant_id=principal.tenant_id, meta=meta,
            event=AuditEvent(
                action, "success", principal.actor_type.value, actor_id=principal.actor_id,
                session_id=principal.session_id, resource_type=resource[0],
                resource_id=str(resource[1]), details=details,
            ),
        )  # fmt: skip

    # ------------------------------------------------------------------ datasets

    async def create_dataset(
        self, principal: Principal, *, name: str, description: str,
        cases: Sequence[tuple[str, Expectation]], meta: RequestMeta,
    ) -> repo.DatasetRow:  # fmt: skip
        user = self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            try:
                row = await repo.create_dataset(
                    session, name=name, description=description, cases=cases, created_by=user
                )
            except repo.NameTaken:
                raise DatasetNameTakenError() from None
            await self._audit(session, principal, "evaluation.dataset_created",
                              ("eval_dataset", row.id), meta, {"cases": len(cases)})  # fmt: skip
        return row

    async def list_datasets(self, principal: Principal) -> list[repo.DatasetRow]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            return await repo.list_datasets(session)

    async def get_dataset(
        self, principal: Principal, dataset_id: uuid.UUID
    ) -> tuple[repo.DatasetRow, list[repo.CaseRow]]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get_dataset(session, dataset_id)
            if row is None:
                raise DatasetNotFoundError()
            return row, await repo.cases(session, dataset_id)

    # ------------------------------------------------------------------ runs

    async def start_run(
        self, principal: Principal, dataset_id: uuid.UUID, *, model: str | None,
        meta: RequestMeta,
    ) -> repo.RunRow:  # fmt: skip
        user = self._user(principal)
        if not self.retrieval_available or self.gateway is None:
            raise EvaluationsUnavailableError()
        alias = model or self.default_model
        route = self.gateway.routes.get(alias) if alias else None
        if alias is None or route is None or route.external or route.quality:
            raise EvaluationModelUnavailableError()
        async with self.db.scoped(principal.tenant_context()) as session:
            if await repo.get_dataset(session, dataset_id) is None:
                raise DatasetNotFoundError()
            if await repo.lock_starts(session) >= MAX_ACTIVE_RUNS:
                raise EvaluationRunActiveError()
            run = await repo.insert_run(session, dataset_id, alias, user)
            await self._audit(session, principal, "evaluation.run_started", ("eval_run", run.id),
                              meta, {"dataset_id": str(dataset_id), "model": alias})  # fmt: skip
        try:
            await self._dispatch(principal, run.id)
        except Exception as exc:
            log.error("evaluation_enqueue_failed", exc_type=type(exc).__name__)
            raise EvaluationEnqueueFailedError() from None
        return run

    async def list_runs(
        self, principal: Principal, *, dataset_id: uuid.UUID | None
    ) -> list[repo.RunRow]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            return await repo.list_runs(session, dataset_id=dataset_id)

    async def get_run(
        self, principal: Principal, run_id: uuid.UUID
    ) -> tuple[repo.RunRow, list[repo.ResultRow]]:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            run = await repo.get_run(session, run_id)
            if run is None:
                raise EvaluationRunNotFoundError()
            return run, await repo.results(session, run_id)

    async def cancel_run(
        self, principal: Principal, run_id: uuid.UUID, *, meta: RequestMeta
    ) -> repo.RunRow:
        self._user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            run = await repo.lock_run(session, run_id)
            if run is None:
                raise EvaluationRunNotFoundError()
            if not run.finished:
                await repo.set_status(session, run_id, "cancelled")
                await self._audit(session, principal, "evaluation.run_cancelled",
                                  ("eval_run", run_id), meta, {})  # fmt: skip
            refreshed = await repo.get_run(session, run_id)
        assert refreshed is not None  # noqa: S101 - read in the same transaction
        return refreshed
