"""Request/response contracts for authentication endpoints (plan §18.10).

Responses never contain password hashes, token hashes or refresh tokens (refresh tokens travel
only in an HttpOnly cookie).
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

SLUG_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class SignupRequest(_Strict):
    email: EmailStr = Field(max_length=320)
    # Policy (12-128 chars) is enforced by the password service; the upper bound here only
    # caps request size before any work happens.
    password: str = Field(min_length=1, max_length=1024)
    full_name: str = Field(default="", max_length=200)
    organization_name: str = Field(min_length=1, max_length=200)
    organization_slug: str = Field(pattern=SLUG_PATTERN)


class LoginRequest(_Strict):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    tenant_slug: str | None = Field(default=None, pattern=SLUG_PATTERN)


class SwitchTenantRequest(_Strict):
    tenant_id: uuid.UUID


class PasswordChangeRequest(_Strict):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=1, max_length=1024)


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str


class TenantOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    role: str


class SessionResponse(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"  # noqa: S105 - token *type*, not a secret
    expires_in: int
    csrf_token: str
    user: UserOut
    tenant: TenantOut
    tenants: list[TenantOut]


class RefreshResponse(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"  # noqa: S105 - token *type*, not a secret
    expires_in: int
    csrf_token: str


class MeResponse(BaseModel):
    user: UserOut
    tenant: TenantOut
    role: str
    permissions: list[str]
    tenants: list[TenantOut]
