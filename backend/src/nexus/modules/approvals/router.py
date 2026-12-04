"""``/v1/approvals`` (Phase 7, ADR-0046). User sessions with ``approvals:decide``.

* ``GET /v1/approvals?status=pending``: the workspace's approval requests, newest first.
* ``GET /v1/approvals/{id}``: one request.
* ``POST /v1/approvals/{id}/approve`` and ``/reject`` with ``{note?}``: decide. 403
  ``approval_self_decision`` for the person who started the run; 409 ``approval_already_decided``
  or ``approval_expired``.

A pending request shows the exact arguments that would be sent; they are cleared once the call
was executed, rejected, expired or cancelled (their SHA-256 stays).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nexus.core.security.principal import Principal
from nexus.modules.approvals.errors import ApprovalError
from nexus.modules.approvals.repository import ApprovalRow
from nexus.modules.approvals.service import ApprovalService
from nexus.modules.identity.deps import MetaDep, require

router = APIRouter(prefix="/v1/approvals", tags=["approvals"])
NO_STORE = {"Cache-Control": "no-store"}


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def _note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if any(ord(ch) < 32 and ch not in "\n\t" for ch in cleaned):
            raise ValueError("the note contains a control character")
        return cleaned or None


class ApprovalOut(BaseModel):
    id: uuid.UUID
    status: str
    run_id: uuid.UUID
    run_url: str
    agent_id: uuid.UUID
    agent_name: str
    run_input: str
    tool: str  # the name the model used
    server: str
    server_tool: str
    tool_id: uuid.UUID
    arguments: dict[str, Any] | None  # null once executed, rejected, expired or cancelled
    arguments_sha256: str
    requested_by: uuid.UUID
    requested_at: datetime
    expires_at: datetime
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    note: str | None
    executed: bool
    # Milestone 2.2: what happened to the executed call, once known: succeeded, failed,
    # refused (not executed), unknown (it may have run; check the target system).
    outcome: str | None = None


class ApprovalListOut(BaseModel):
    items: list[ApprovalOut]


def _out(row: ApprovalRow) -> ApprovalOut:
    return ApprovalOut(
        id=row.id, status=row.status, run_id=row.run_id, run_url=f"/v1/agent-runs/{row.run_id}",
        agent_id=row.agent_id, agent_name=row.agent_name, run_input=row.run_input,
        tool=row.tool_name, server=row.server_alias, server_tool=row.server_tool,
        tool_id=row.tool_id, arguments=row.arguments, arguments_sha256=row.arguments_sha256,
        requested_by=row.requested_by, requested_at=row.requested_at, expires_at=row.expires_at,
        decided_by=row.decided_by, decided_at=row.decided_at, note=row.note,
        executed=row.executed, outcome=row.outcome,
    )  # fmt: skip


def get_approvals(request: Request) -> ApprovalService:
    service: ApprovalService = request.app.state.approvals
    return service


ApprovalsDep = Annotated[ApprovalService, Depends(get_approvals)]
Decider = Annotated[Principal, Depends(require("approvals:decide"))]


@router.get("", response_model=ApprovalListOut)
async def list_approvals(
    principal: Decider,
    approvals: ApprovalsDep,
    status: Annotated[
        Literal["pending", "approved", "rejected", "expired", "cancelled"] | None, Query()
    ] = None,
) -> JSONResponse:
    rows = await approvals.list(principal, status=status)
    body = ApprovalListOut(items=[_out(r) for r in rows])
    return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)


@router.get("/{approval_id}", response_model=ApprovalOut)
async def get_approval(
    approval_id: uuid.UUID, principal: Decider, approvals: ApprovalsDep
) -> JSONResponse:
    row = await approvals.get(principal, approval_id)
    return JSONResponse(_out(row).model_dump(mode="json"), headers=NO_STORE)


async def _decide(
    approval_id: uuid.UUID, body: DecisionIn, principal: Principal, approvals: ApprovalService,
    meta: Any, *, approved: bool,
) -> JSONResponse:  # fmt: skip
    row = await approvals.decide(
        principal, approval_id, approved=approved, note=body.note, meta=meta
    )
    return JSONResponse(_out(row).model_dump(mode="json"), headers=NO_STORE)


@router.post("/{approval_id}/approve", response_model=ApprovalOut)
async def approve(
    approval_id: uuid.UUID, body: DecisionIn, principal: Decider, approvals: ApprovalsDep,
    meta: MetaDep,
) -> JSONResponse:  # fmt: skip
    return await _decide(approval_id, body, principal, approvals, meta, approved=True)


@router.post("/{approval_id}/reject", response_model=ApprovalOut)
async def reject(
    approval_id: uuid.UUID, body: DecisionIn, principal: Decider, approvals: ApprovalsDep,
    meta: MetaDep,
) -> JSONResponse:  # fmt: skip
    return await _decide(approval_id, body, principal, approvals, meta, approved=False)


async def _approval_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, ApprovalError) else ApprovalError()
    body = {
        "type": "about:blank", "title": err.title, "status": err.status, "detail": err.message,
        "code": err.code,
    }  # fmt: skip
    return JSONResponse(body, status_code=err.status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(ApprovalError, _approval_error)
