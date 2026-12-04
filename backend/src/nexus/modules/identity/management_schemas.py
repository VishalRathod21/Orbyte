"""Request/response contracts for management endpoints (plan §18.10, M1 step 7).

* Requests reject unknown fields (``extra="forbid"``) and bound every string.
* Responses never contain token hashes, key hashes or invitation tokens, apart from the
  one-time ``token`` / ``secret`` fields of the two creation responses.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

ROLE_PATTERN = r"^[a-z][a-z0-9_]{1,31}$"

MemberStatus = Literal["active", "revoked", "all"]
InvitationStatus = Literal["pending", "expired", "accepted", "revoked", "all"]
ApiKeyStatus = Literal["active", "expired", "revoked", "all"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------- tenant


class TenantUpdateRequest(_Strict):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    # Replaces the whole settings object. Size, depth and "no credentials" are checked in the
    # service, and the database caps it again (16 KB JSON object).
    settings: dict[str, Any] | None = None


class TenantDetail(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    plan: str
    status: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------- members


class MemberUser(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str


class MemberOut(BaseModel):
    membership_id: uuid.UUID
    user: MemberUser
    role: str
    status: str
    created_at: datetime


class MemberPage(BaseModel):
    items: list[MemberOut]
    next_cursor: str | None


class RoleChangeRequest(_Strict):
    role: str = Field(pattern=ROLE_PATTERN)


# ---------------------------------------------------------------------------- roles


class RoleOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    rank: int
    permissions: list[str]


# ---------------------------------------------------------------------------- invitations


class InvitationCreateRequest(_Strict):
    email: EmailStr = Field(max_length=320)
    role: str = Field(pattern=ROLE_PATTERN)


class InvitationOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    status: str
    invited_by: uuid.UUID
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None
    revoked_at: datetime | None


class InvitationCreated(BaseModel):
    invitation: InvitationOut
    token: str = Field(description="Shown once. Only its SHA-256 hash is stored.")


class InvitationPage(BaseModel):
    items: list[InvitationOut]
    next_cursor: str | None


class InvitationAcceptRequest(_Strict):
    token: str = Field(min_length=1, max_length=64)
    # Existing account: its current password. New account: the new password (policy applies).
    password: str = Field(min_length=1, max_length=1024)
    full_name: str | None = Field(default=None, max_length=200)


# ---------------------------------------------------------------------------- API keys


class ApiKeyCreateRequest(_Strict):
    name: str = Field(min_length=1, max_length=100)
    role: str = Field(pattern=ROLE_PATTERN)
    expires_at: datetime | None = None


class ApiKeyOut(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    role: str
    status: str
    created_by: uuid.UUID
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(BaseModel):
    api_key: ApiKeyOut
    secret: str = Field(description="The full key. Shown once; only its SHA-256 hash is stored.")


class ApiKeyPage(BaseModel):
    items: list[ApiKeyOut]
    next_cursor: str | None
