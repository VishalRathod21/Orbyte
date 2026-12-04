"""Opaque bearer secrets (refresh tokens): random values that are stored only as SHA-256 hashes.

Refresh tokens are 256-bit random values (URL-safe base64, 43 characters). The database stores
only ``sha256(token)``. Because tokens are high-entropy, a plain SHA-256 is sufficient (no salt or
slow hash is needed), and lookups by hash stay O(1).
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from typing import Final

REFRESH_TOKEN_BYTES: Final = 32
_TOKEN_RE: Final = re.compile(r"^[A-Za-z0-9_-]{43}$")


class InvalidOpaqueTokenError(ValueError):
    """Malformed token presented by a client. The message never contains the token."""


@dataclass(frozen=True, slots=True)
class OpaqueToken:
    value: str = field(repr=False)
    digest: bytes = field(repr=False)


def new_refresh_token() -> OpaqueToken:
    value = secrets.token_urlsafe(REFRESH_TOKEN_BYTES)
    return OpaqueToken(value=value, digest=hashlib.sha256(value.encode("ascii")).digest())


def refresh_token_digest(value: str) -> bytes:
    """Hash a client-presented refresh token after validating its shape."""
    if not isinstance(value, str) or not _TOKEN_RE.match(value):
        raise InvalidOpaqueTokenError("malformed refresh token")
    return hashlib.sha256(value.encode("ascii")).digest()


# Invitation tokens (step 7) have the same shape and storage: 256-bit random, shown once to the
# inviter, stored only as sha256(token), single-use (accepted_at), expiring (expires_at).
new_invitation_token = new_refresh_token


def invitation_token_digest(value: str) -> bytes:
    """Hash a client-presented invitation token after validating its shape."""
    if not isinstance(value, str) or not _TOKEN_RE.match(value):
        raise InvalidOpaqueTokenError("malformed invitation token")
    return hashlib.sha256(value.encode("ascii")).digest()
