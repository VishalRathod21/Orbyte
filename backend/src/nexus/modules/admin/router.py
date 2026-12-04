"""``GET /v1/admin/overview`` (Phase 9, ADR-0048): the workspace at a glance for owners and admins.

``tenant:update`` (owners and admins; API keys can never hold it). Counts and switches only, never
document text, questions or answers. Policy switches are changed with ``PATCH /v1/tenant``
(``settings``): ``agents_enabled`` and ``tools_enabled`` are on unless set to exactly ``false``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantDatabase
from nexus.modules.admin.overview import overview
from nexus.modules.identity.deps import require

router = APIRouter(prefix="/v1/admin", tags=["admin"])
Admin = Annotated[Principal, Depends(require("tenant:update"))]


@router.get("/overview")
async def get_overview(request: Request, principal: Admin) -> JSONResponse:
    db: TenantDatabase = request.app.state.agents.db
    async with db.scoped(principal.tenant_context()) as session:
        body: dict[str, Any] = await overview(session)
    # Milestone 3: the usage rows carry `day` as a date, which JSONResponse cannot serialise (500
    # for any workspace with model calls in the last 30 days). Encoded like every response model:
    # an ISO date string, the same as GET /v1/llm/usage.
    return JSONResponse(jsonable_encoder(body), headers={"Cache-Control": "no-store"})


def install(app: FastAPI) -> None:
    app.include_router(router)
