"""``GET /v1/audit-log``: user session only, ``audit:read`` (owner/admin). Never API keys (U6)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from pydantic import BaseModel

from nexus.core.pagination import DEFAULT_PAGE_SIZE, MAX_CURSOR_LENGTH, MAX_PAGE_SIZE
from nexus.core.security.authorization import AuthorizationDenied
from nexus.core.security.principal import Principal
from nexus.modules.audit.query import (
    AuditEntry,
    AuditFilters,
    AuditQueryService,
    InvalidAuditQueryError,
)
from nexus.modules.identity.deps import require
from nexus.modules.identity.errors import ForbiddenError, PolicyViolationError

router = APIRouter(prefix="/v1", tags=["audit"])

ACTION_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"
RESOURCE_TYPE_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"


class AuditEntryOut(BaseModel):
    id: uuid.UUID
    created_at: datetime
    actor_type: str
    actor_id: uuid.UUID | None
    session_id: uuid.UUID | None
    action: str
    resource_type: str | None
    resource_id: str | None
    outcome: str
    request_id: str | None
    ip: str | None
    user_agent: str | None
    details: dict[str, Any]


class AuditPageOut(BaseModel):
    items: list[AuditEntryOut]
    next_cursor: str | None


def get_audit_query(request: Request) -> AuditQueryService:
    service: AuditQueryService = request.app.state.audit_query
    return service


AuditReader = Annotated[Principal, Depends(require("audit:read"))]


@router.get("/audit-log", response_model=AuditPageOut)
async def list_audit_log(
    *,
    principal: AuditReader,
    service: Annotated[AuditQueryService, Depends(get_audit_query)],
    action: Annotated[str | None, Query(max_length=100, pattern=ACTION_PATTERN)] = None,
    actor_id: uuid.UUID | None = None,
    outcome: Literal["success", "failure", "denied"] | None = None,
    resource_type: Annotated[str | None, Query(pattern=RESOURCE_TYPE_PATTERN)] = None,
    resource_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    since: Annotated[datetime | None, Query(alias="from")] = None,
    until: Annotated[datetime | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(min_length=1, max_length=MAX_CURSOR_LENGTH)] = None,
) -> AuditPageOut:
    filters = AuditFilters(
        action=action,
        actor_id=actor_id,
        outcome=outcome,
        resource_type=resource_type,
        resource_id=resource_id,
        since=since,
        until=until,
    )
    try:
        page = await service.query(principal, filters, cursor=cursor, limit=limit)
    except AuthorizationDenied:  # unreachable behind require(); defence in depth
        raise ForbiddenError() from None
    except InvalidAuditQueryError as exc:
        raise PolicyViolationError(str(exc)) from None
    return AuditPageOut(
        items=[_out(e) for e in page.items],
        next_cursor=page.next_cursor,
    )


def _out(entry: AuditEntry) -> AuditEntryOut:
    return AuditEntryOut(
        id=entry.id,
        created_at=entry.created_at,
        actor_type=entry.actor_type,
        actor_id=entry.actor_id,
        session_id=entry.session_id,
        action=entry.action,
        resource_type=entry.resource_type,
        resource_id=entry.resource_id,
        outcome=entry.outcome,
        request_id=entry.request_id,
        ip=entry.ip,
        user_agent=entry.user_agent,
        details=entry.details,
    )


def install(app: FastAPI) -> None:
    app.include_router(router)
