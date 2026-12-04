"""Authentication HTTP endpoints (plan §18.10) and cookie handling (plan §18.6)."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, FastAPI, Request, Response, status
from fastapi.responses import JSONResponse

from nexus.core.config import Settings
from nexus.modules.identity.deps import IdentityDep, MetaDep, UserPrincipalDep
from nexus.modules.identity.errors import IdentityError
from nexus.modules.identity.management_router import router as management_router
from nexus.modules.identity.management_schemas import InvitationAcceptRequest
from nexus.modules.identity.schemas import (
    LoginRequest,
    MeResponse,
    PasswordChangeRequest,
    RefreshResponse,
    SessionResponse,
    SignupRequest,
    SwitchTenantRequest,
    TenantOut,
    UserOut,
)
from nexus.modules.identity.service import CsrfInputs, RefreshGrant, SessionGrant

router = APIRouter(prefix="/v1", tags=["auth"])
wellknown_router = APIRouter(tags=["auth"])

REFRESH_COOKIE_PATH = "/v1/auth"
CSRF_HEADER = "x-csrf-token"


# ---------------------------------------------------------------------------- cookies


def cookie_names(settings: Settings) -> tuple[str, str]:
    """(refresh, csrf). The __Secure-/__Host- prefixes require the Secure attribute."""
    if settings.auth_cookie_secure:
        return "__Secure-nexus_refresh", "__Host-nexus_csrf"
    return "nexus_refresh", "nexus_csrf"


def _set_cookies(
    response: Response, settings: Settings, *, refresh: str, expires: datetime, csrf: str
) -> None:
    refresh_name, csrf_name = cookie_names(settings)
    max_age = max(0, int((expires - datetime.now(UTC)).total_seconds()))
    response.set_cookie(
        refresh_name,
        refresh,
        max_age=max_age,
        path=REFRESH_COOKIE_PATH,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="strict",
    )
    # Readable by JavaScript by design (double-submit); bound to the session by HMAC.
    response.set_cookie(
        csrf_name,
        csrf,
        max_age=max_age,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=False,
        samesite="strict",
    )


def _clear_cookies(response: Response, settings: Settings) -> None:
    refresh_name, csrf_name = cookie_names(settings)
    response.delete_cookie(
        refresh_name,
        path=REFRESH_COOKIE_PATH,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="strict",
    )
    response.delete_cookie(
        csrf_name, path="/", secure=settings.auth_cookie_secure, httponly=False, samesite="strict"
    )


def _csrf_inputs(request: Request, settings: Settings) -> CsrfInputs:
    _, csrf_name = cookie_names(settings)
    return CsrfInputs(
        header_token=request.headers.get(CSRF_HEADER),
        cookie_token=request.cookies.get(csrf_name),
        origin=request.headers.get("origin"),
        sec_fetch_site=request.headers.get("sec-fetch-site"),
    )


def _session_body(grant: SessionGrant) -> SessionResponse:
    def tenant(t: object) -> TenantOut:
        return TenantOut(id=t.id, slug=t.slug, name=t.name, role=t.role)  # type: ignore[attr-defined]

    return SessionResponse(
        access_token=grant.access_token,
        expires_in=grant.expires_in,
        csrf_token=grant.csrf_token,
        user=UserOut(id=grant.user.id, email=grant.user.email, full_name=grant.user.full_name),
        tenant=tenant(grant.tenant),
        tenants=[tenant(t) for t in grant.tenants],
    )


def _with_session(grant: SessionGrant, settings: Settings, status_code: int = 200) -> JSONResponse:
    response = JSONResponse(_session_body(grant).model_dump(mode="json"), status_code=status_code)
    _set_cookies(
        response,
        settings,
        refresh=grant.refresh_token.value,
        expires=grant.refresh_expires_at,
        csrf=grant.csrf_token,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------- endpoints


@router.post("/auth/signup", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
async def signup(body: SignupRequest, identity: IdentityDep, meta: MetaDep) -> JSONResponse:
    grant = await identity.signup(
        email=body.email,
        password=body.password,
        full_name=body.full_name,
        organization_name=body.organization_name,
        organization_slug=body.organization_slug,
        meta=meta,
    )
    return _with_session(grant, identity.settings, status.HTTP_201_CREATED)


@router.post("/auth/login", response_model=SessionResponse)
async def login(body: LoginRequest, identity: IdentityDep, meta: MetaDep) -> JSONResponse:
    grant = await identity.login(
        email=body.email, password=body.password, tenant_slug=body.tenant_slug, meta=meta
    )
    return _with_session(grant, identity.settings)


@router.post("/auth/refresh", response_model=RefreshResponse)
async def refresh(request: Request, identity: IdentityDep, meta: MetaDep) -> JSONResponse:
    settings = identity.settings
    refresh_name, _ = cookie_names(settings)
    grant: RefreshGrant = await identity.refresh(
        refresh_value=request.cookies.get(refresh_name),
        csrf=_csrf_inputs(request, settings),
        meta=meta,
    )
    body = RefreshResponse(
        access_token=grant.access_token, expires_in=grant.expires_in, csrf_token=grant.csrf_token
    )
    response = JSONResponse(body.model_dump(mode="json"))
    _set_cookies(
        response,
        settings,
        refresh=grant.refresh_token.value,
        expires=grant.refresh_expires_at,
        csrf=grant.csrf_token,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, identity: IdentityDep, meta: MetaDep) -> Response:
    settings = identity.settings
    refresh_name, _ = cookie_names(settings)
    await identity.logout(
        refresh_value=request.cookies.get(refresh_name),
        csrf=_csrf_inputs(request, settings),
        meta=meta,
    )
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_cookies(response, settings)
    return response


@router.post("/auth/switch-tenant", response_model=SessionResponse)
async def switch_tenant(
    body: SwitchTenantRequest, principal: UserPrincipalDep, identity: IdentityDep, meta: MetaDep
) -> JSONResponse:
    grant = await identity.switch_tenant(principal, tenant_id=body.tenant_id, meta=meta)
    return _with_session(grant, identity.settings)


@router.get("/me", response_model=MeResponse)
async def me(principal: UserPrincipalDep, identity: IdentityDep) -> MeResponse:
    view = await identity.me(principal)
    return MeResponse(
        user=UserOut(id=view.user.id, email=view.user.email, full_name=view.user.full_name),
        tenant=TenantOut(
            id=view.tenant.id, slug=view.tenant.slug, name=view.tenant.name, role=view.tenant.role
        ),
        role=principal.role,
        permissions=list(view.permissions),
        tenants=[TenantOut(id=t.id, slug=t.slug, name=t.name, role=t.role) for t in view.tenants],
    )


@router.post("/me/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: PasswordChangeRequest, principal: UserPrincipalDep, identity: IdentityDep, meta: MetaDep
) -> Response:
    await identity.change_password(
        principal,
        current_password=body.current_password,
        new_password=body.new_password,
        meta=meta,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/invitations/accept", response_model=SessionResponse)
async def accept_invitation(
    body: InvitationAcceptRequest, identity: IdentityDep, meta: MetaDep
) -> JSONResponse:
    """Public (the token is the credential). Rate-limited per IP; generic 400 for any bad token."""
    grant = await identity.accept_invitation(
        token=body.token, password=body.password, full_name=body.full_name, meta=meta
    )
    return _with_session(grant, identity.settings)


@wellknown_router.get("/.well-known/jwks.json")
async def jwks(identity: IdentityDep) -> JSONResponse:
    """Public signing keys only (active + previous during rotation)."""
    return JSONResponse(
        identity.tokens.keyring.jwks(), headers={"Cache-Control": "public, max-age=300"}
    )


# ---------------------------------------------------------------------------- errors


async def _identity_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, IdentityError) else IdentityError()
    body = {"type": "about:blank", "title": err.title, "status": err.status, "detail": err.detail}
    return JSONResponse(
        body, status_code=err.status, headers=err.headers, media_type="application/problem+json"
    )


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.include_router(management_router)
    app.include_router(wellknown_router)
    app.add_exception_handler(IdentityError, _identity_error)
