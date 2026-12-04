"""FastAPI authentication dependencies (public API for other modules' routers).

``current_principal`` resolves a verified principal on EVERY request: a user session (JWT, then
session/user/membership/tenant status) or an API key (prefix + constant-time hash, then key and
tenant status), with role permissions loaded from the database (decision D4). Only the
``Authorization`` and ``X-API-Key`` headers are consulted; cookies are ignored, so these endpoints
cannot be forged cross-site (plan §18.6).

Status codes: 401 = not authenticated; 403 = authenticated but not permitted (including API keys
on user-only routes and suspended tenants); 404 = resource not visible in this tenant (RLS).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request

from nexus.core.security.authorization import AuthorizationDenied, DenialReason, authorize
from nexus.core.security.permissions import ALL_PERMISSIONS
from nexus.core.security.principal import Principal
from nexus.modules.audit.service import RequestMeta
from nexus.modules.identity.errors import (
    AmbiguousCredentialsError,
    ForbiddenError,
    UnauthenticatedError,
)
from nexus.modules.identity.service import IdentityService


def get_identity(request: Request) -> IdentityService:
    service: IdentityService = request.app.state.identity
    return service


IdentityDep = Annotated[IdentityService, Depends(get_identity)]


def _client_ip(request: Request) -> str | None:
    """A syntactically valid IP or None (stored as inet; never trust arbitrary host strings)."""
    host = request.client.host if request.client else None
    if not host:
        return None
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


def request_meta(request: Request) -> RequestMeta:
    return RequestMeta(
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        request_id=getattr(request.state, "request_id", None),
    )


MetaDep = Annotated[RequestMeta, Depends(request_meta)]


async def current_principal(request: Request, identity: IdentityDep) -> Principal:
    """Any authenticated principal: user session (Bearer) or API key (X-API-Key).

    Authority always comes from the database on this request (decision D4), never from the token
    or client input. Sending both credentials is ambiguous and rejected (400).
    """
    api_key = request.headers.get("x-api-key")
    authorization = request.headers.get("authorization")
    if api_key is not None and authorization:
        raise AmbiguousCredentialsError()
    if api_key is not None:
        return await identity.resolve_api_key_principal(api_key)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise UnauthenticatedError()
    return await identity.resolve_principal(token.strip())


PrincipalDep = Annotated[Principal, Depends(current_principal)]


async def current_user_principal(
    principal: PrincipalDep, identity: IdentityDep, meta: MetaDep
) -> Principal:
    """User-session-only endpoints (plan §18.7): API keys are authenticated but not permitted."""
    if principal.is_api_key:
        await identity.record_denial(
            principal, None, meta, reason=DenialReason.API_KEY_NOT_ALLOWED.value
        )
        raise ForbiddenError("API keys cannot use this endpoint")
    return principal


UserPrincipalDep = Annotated[Principal, Depends(current_user_principal)]


def require(permission: str, *, allow_api_key: bool = False) -> Callable[..., Awaitable[Principal]]:
    """Dependency factory: the principal must hold ``permission``.

    * The permission must exist in the catalog (a typo fails at import time, never at runtime).
    * API keys are denied unless the route explicitly opts in (secure default).
    * Denials return 403 and are audited in an independent transaction.
    """
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"unknown permission: {permission!r}")

    async def dependency(
        principal: PrincipalDep, identity: IdentityDep, meta: MetaDep
    ) -> Principal:
        try:
            authorize(principal, permission, allow_api_key=allow_api_key)
        except AuthorizationDenied as exc:
            await identity.record_denial(principal, permission, meta, reason=exc.reason.value)
            raise ForbiddenError() from None
        return principal

    return dependency
