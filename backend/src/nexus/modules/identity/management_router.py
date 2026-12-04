"""Management HTTP endpoints (plan §18.10). Thin: validation here, rules in ManagementService.

Authentication classes (plan §18.7):
* session or API key: ``GET /tenant``, ``GET /members``, ``GET /roles``;
* user session only: every other route here. ``require(...)`` without ``allow_api_key`` rejects
  API keys with 403, and the service re-checks.

Cross-tenant ids return 404, the same as ids that don't exist.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from nexus.core.pagination import DEFAULT_PAGE_SIZE, MAX_CURSOR_LENGTH, MAX_PAGE_SIZE
from nexus.core.security.principal import Principal
from nexus.modules.identity import management_repository as mrepo
from nexus.modules.identity.deps import MetaDep, UserPrincipalDep, require
from nexus.modules.identity.management import ManagementService
from nexus.modules.identity.management_schemas import (
    ApiKeyCreated,
    ApiKeyCreateRequest,
    ApiKeyOut,
    ApiKeyPage,
    ApiKeyStatus,
    InvitationCreated,
    InvitationCreateRequest,
    InvitationOut,
    InvitationPage,
    InvitationStatus,
    MemberOut,
    MemberPage,
    MemberStatus,
    MemberUser,
    RoleChangeRequest,
    RoleOut,
    TenantDetail,
    TenantUpdateRequest,
)

router = APIRouter(prefix="/v1", tags=["management"])


def get_management(request: Request) -> ManagementService:
    service: ManagementService = request.app.state.management
    return service


ManagementDep = Annotated[ManagementService, Depends(get_management)]
Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
Cursor = Annotated[str | None, Query(min_length=1, max_length=MAX_CURSOR_LENGTH)]

TenantReader = Annotated[Principal, Depends(require("tenant:read", allow_api_key=True))]
TenantUpdater = Annotated[Principal, Depends(require("tenant:update"))]
MemberReader = Annotated[Principal, Depends(require("members:read", allow_api_key=True))]
MemberManager = Annotated[Principal, Depends(require("members:manage"))]
RoleReader = Annotated[Principal, Depends(require("roles:read", allow_api_key=True))]
KeyManager = Annotated[Principal, Depends(require("apikeys:manage"))]


def _filter(value: str) -> str | None:
    return None if value == "all" else value


def _no_store(body: BaseModel, status_code: int = status.HTTP_201_CREATED) -> JSONResponse:
    """Creation responses carrying a one-time secret must never be cached."""
    return JSONResponse(
        body.model_dump(mode="json"), status_code=status_code, headers={"Cache-Control": "no-store"}
    )


# ---------------------------------------------------------------------------- views


def _tenant(t: mrepo.TenantRow) -> TenantDetail:
    return TenantDetail(
        id=t.id,
        slug=t.slug,
        name=t.name,
        plan=t.plan,
        status=t.status,
        settings=t.settings,
        created_at=t.created_at,
        updated_at=t.updated_at,
    )


def _member(m: mrepo.MemberRow) -> MemberOut:
    return MemberOut(
        membership_id=m.membership_id,
        user=MemberUser(id=m.user_id, email=m.email, full_name=m.full_name),
        role=m.role,
        status=m.status,
        created_at=m.created_at,
    )


def _invitation(i: mrepo.InvitationRow) -> InvitationOut:
    return InvitationOut(
        id=i.id,
        email=i.email,
        role=i.role,
        status=i.status,
        invited_by=i.invited_by,
        created_at=i.created_at,
        expires_at=i.expires_at,
        accepted_at=i.accepted_at,
        revoked_at=i.revoked_at,
    )


def _key(k: mrepo.ApiKeyRow) -> ApiKeyOut:
    return ApiKeyOut(
        id=k.id,
        name=k.name,
        prefix=k.prefix,
        role=k.role,
        status=k.status,
        created_by=k.created_by,
        created_at=k.created_at,
        expires_at=k.expires_at,
        last_used_at=k.last_used_at,
        revoked_at=k.revoked_at,
    )


# ---------------------------------------------------------------------------- tenant


@router.get("/tenant", response_model=TenantDetail)
async def get_tenant(
    principal: TenantReader, service: ManagementDep, meta: MetaDep
) -> TenantDetail:
    return _tenant(await service.get_tenant(principal, meta))


@router.patch("/tenant", response_model=TenantDetail)
async def update_tenant(
    body: TenantUpdateRequest, principal: TenantUpdater, service: ManagementDep, meta: MetaDep
) -> TenantDetail:
    updated = await service.update_tenant(
        principal, name=body.name, settings=body.settings, meta=meta
    )
    return _tenant(updated)


# ---------------------------------------------------------------------------- members


@router.get("/members", response_model=MemberPage)
async def list_members(
    *,
    principal: MemberReader,
    service: ManagementDep,
    meta: MetaDep,
    status_: Annotated[MemberStatus, Query(alias="status")] = "active",
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: Cursor = None,
) -> MemberPage:
    page = await service.list_members(
        principal, status=_filter(status_), cursor=cursor, limit=limit, meta=meta
    )
    return MemberPage(items=[_member(m) for m in page.items], next_cursor=page.next_cursor)


@router.patch("/members/{membership_id}", response_model=MemberOut)
async def change_member_role(
    membership_id: uuid.UUID,
    body: RoleChangeRequest,
    principal: MemberManager,
    service: ManagementDep,
    meta: MetaDep,
) -> MemberOut:
    member = await service.change_member_role(
        principal, membership_id=membership_id, role=body.role, meta=meta
    )
    return _member(member)


@router.delete("/members/{membership_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    membership_id: uuid.UUID, principal: UserPrincipalDep, service: ManagementDep, meta: MetaDep
) -> Response:
    # Session-only. Self-leave needs no permission; removing others needs members:manage
    # (decided by the policy once the target is loaded).
    await service.remove_member(principal, membership_id=membership_id, meta=meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------- roles


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(principal: RoleReader, service: ManagementDep, meta: MetaDep) -> list[RoleOut]:
    return [
        RoleOut(
            id=r.id,
            name=r.name,
            description=r.description,
            rank=r.rank,
            permissions=list(r.permissions),
        )
        for r in await service.list_roles(principal, meta)
    ]


# ---------------------------------------------------------------------------- invitations


@router.post("/invitations", response_model=InvitationCreated, status_code=status.HTTP_201_CREATED)
async def create_invitation(
    body: InvitationCreateRequest, principal: MemberManager, service: ManagementDep, meta: MetaDep
) -> JSONResponse:
    invitation, token = await service.create_invitation(
        principal, email=str(body.email), role=body.role, meta=meta
    )
    return _no_store(InvitationCreated(invitation=_invitation(invitation), token=token))


@router.get("/invitations", response_model=InvitationPage)
async def list_invitations(
    *,
    principal: MemberManager,
    service: ManagementDep,
    meta: MetaDep,
    status_: Annotated[InvitationStatus, Query(alias="status")] = "pending",
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: Cursor = None,
) -> InvitationPage:
    page = await service.list_invitations(
        principal, status=_filter(status_), cursor=cursor, limit=limit, meta=meta
    )
    return InvitationPage(items=[_invitation(i) for i in page.items], next_cursor=page.next_cursor)


@router.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invitation(
    invitation_id: uuid.UUID, principal: MemberManager, service: ManagementDep, meta: MetaDep
) -> Response:
    await service.revoke_invitation(principal, invitation_id=invitation_id, meta=meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------- API keys


@router.get("/api-keys", response_model=ApiKeyPage)
async def list_api_keys(
    *,
    principal: KeyManager,
    service: ManagementDep,
    meta: MetaDep,
    status_: Annotated[ApiKeyStatus, Query(alias="status")] = "active",
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: Cursor = None,
) -> ApiKeyPage:
    page = await service.list_api_keys(
        principal, status=_filter(status_), cursor=cursor, limit=limit, meta=meta
    )
    return ApiKeyPage(items=[_key(k) for k in page.items], next_cursor=page.next_cursor)


@router.post("/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    body: ApiKeyCreateRequest, principal: KeyManager, service: ManagementDep, meta: MetaDep
) -> JSONResponse:
    key, secret = await service.create_api_key(
        principal, name=body.name, role=body.role, expires_at=body.expires_at, meta=meta
    )
    return _no_store(ApiKeyCreated(api_key=_key(key), secret=secret))


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    key_id: uuid.UUID, principal: KeyManager, service: ManagementDep, meta: MetaDep
) -> Response:
    await service.revoke_api_key(principal, key_id=key_id, meta=meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
