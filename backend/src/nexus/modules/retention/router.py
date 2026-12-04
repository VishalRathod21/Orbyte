"""``/v1/retention`` (Milestone 4.1): the workspace's retention policy.

* ``GET``: the effective policy, the workspace's overrides, the platform defaults and limits, and
  whether the caller may edit. ``tenant:read`` (API keys allowed: read-only, no content).
* ``PUT``: change overrides (``null`` = the platform default). Session users holding
  ``tenant:update`` reach the service, which then requires the **owner** role; the database
  enforces the same (RLS) and the limits (CHECK constraints).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from nexus.core.security.principal import Principal
from nexus.modules.identity.deps import MetaDep, require
from nexus.modules.retention.policy import BOUNDS
from nexus.modules.retention.settings import RetentionSettingsService

router = APIRouter(prefix="/v1/retention", tags=["retention"])
Reader = Annotated[Principal, Depends(require("tenant:read", allow_api_key=True))]
Editor = Annotated[Principal, Depends(require("tenant:update"))]


def _days(name: str) -> Any:
    low, high = BOUNDS[name]
    return Field(default=None, ge=low, le=high)


class RetentionUpdate(BaseModel):
    """Only the fields sent change; ``null`` resets one to the platform default."""

    model_config = ConfigDict(extra="forbid")

    deleted_document_grace_days: int | None = _days("deleted_document_grace_days")
    conversation_days: int | None = _days("conversation_days")
    agent_run_days: int | None = _days("agent_run_days")
    eval_answer_days: int | None = _days("eval_answer_days")
    audit_days: int | None = _days("audit_days")


class DaysBound(BaseModel):
    min: int
    max: int


class RetentionPlatform(BaseModel):
    backup_retention_days: int
    deleted_conversation_grace_days: int
    api_key_default_expiry_days: int
    legal_holds_override_retention: bool


class RetentionOut(BaseModel):
    effective: dict[str, int]
    overrides: dict[str, int | None]
    defaults: dict[str, int]
    bounds: dict[str, DaysBound]
    can_edit: bool
    platform: RetentionPlatform


def _service(request: Request) -> RetentionSettingsService:
    service: RetentionSettingsService = request.app.state.retention
    return service


def _out(body: dict[str, Any]) -> JSONResponse:
    return JSONResponse(RetentionOut.model_validate(body).model_dump(mode="json"),
                        headers={"Cache-Control": "no-store"})  # fmt: skip


@router.get("", response_model=RetentionOut)
async def get_retention(request: Request, principal: Reader) -> JSONResponse:
    return _out(await _service(request).get(principal))


@router.put("", response_model=RetentionOut)
async def put_retention(
    request: Request, body: RetentionUpdate, principal: Editor, meta: MetaDep
) -> JSONResponse:
    values = body.model_dump(exclude_unset=True)
    return _out(await _service(request).update(principal, values, meta))


def install(app: FastAPI) -> None:
    app.include_router(router)
