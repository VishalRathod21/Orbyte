"""Signed double-submit CSRF tokens (plan §18.6, ADR-0012, U4).

Token format::

    b64url(r) "." b64url(HMAC-SHA256(secret, b"csrf.v1." + session_id + b"." + r))

``r`` is 32 random bytes. Tokens are bound to one session, and **always issued with the current
secret**. Previous secrets (``NEXUS_CSRF_PREVIOUS_SECRETS``) only *validate* during a controlled
rotation window. A token accepted by a previous secret is reported as such, so the caller
re-issues a current one.

Request-level checks (header == cookie, Origin allowlist, Sec-Fetch-Site) are separate from the
cryptographic binding, so callers can reject early before any database lookup.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Self

from nexus.core.config import Settings

_VERSION: Final = b"csrf.v1."
_RANDOM_BYTES: Final = 32
_MAX_TOKEN_LENGTH: Final = 200
_ALLOWED_FETCH_SITES: Final = frozenset({"same-origin", "same-site", "none"})


class CsrfFailure(StrEnum):
    MISSING = "missing"
    MISMATCH = "mismatch"
    ORIGIN = "origin"
    FETCH_SITE = "fetch_site"
    SIGNATURE = "signature"


class CsrfError(Exception):
    def __init__(self, reason: CsrfFailure) -> None:
        super().__init__(f"csrf check failed: {reason.value}")  # never includes the token
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CsrfVerification:
    """Result of a successful binding check. ``rotated`` means a previous secret matched."""

    rotated: bool


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class CsrfTokens:
    def __init__(self, current_secret: bytes, previous_secrets: Sequence[bytes] = ()) -> None:
        if len(current_secret) < 32:
            raise ValueError("CSRF secret must be at least 32 bytes")
        self._current = current_secret
        self._previous = tuple(previous_secrets)

    def __repr__(self) -> str:  # never render secrets
        return f"CsrfTokens(previous_secrets={len(self._previous)})"

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            settings.csrf_secret.get_secret_value().encode(),
            [s.get_secret_value().encode() for s in settings.csrf_previous_secrets],
        )

    @staticmethod
    def _mac(secret: bytes, session_id: uuid.UUID, nonce: bytes) -> bytes:
        message = _VERSION + str(session_id).encode() + b"." + nonce
        return hmac.new(secret, message, hashlib.sha256).digest()

    def issue(self, session_id: uuid.UUID) -> str:
        nonce = secrets.token_bytes(_RANDOM_BYTES)
        return f"{_b64(nonce)}.{_b64(self._mac(self._current, session_id, nonce))}"

    def verify(self, token: str, session_id: uuid.UUID) -> CsrfVerification:
        """Constant-time check of the HMAC binding to ``session_id``."""
        if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH:
            raise CsrfError(CsrfFailure.SIGNATURE)
        nonce_b64, _, mac_b64 = token.partition(".")
        try:
            nonce, mac = _unb64(nonce_b64), _unb64(mac_b64)
        except (binascii.Error, ValueError):
            raise CsrfError(CsrfFailure.SIGNATURE) from None
        if len(nonce) != _RANDOM_BYTES:
            raise CsrfError(CsrfFailure.SIGNATURE)
        if hmac.compare_digest(mac, self._mac(self._current, session_id, nonce)):
            return CsrfVerification(rotated=False)
        for previous in self._previous:
            if hmac.compare_digest(mac, self._mac(previous, session_id, nonce)):
                return CsrfVerification(rotated=True)
        raise CsrfError(CsrfFailure.SIGNATURE)


def check_request(
    *,
    header_token: str | None,
    cookie_token: str | None,
    origin: str | None,
    sec_fetch_site: str | None,
    allowed_origins: Sequence[str],
) -> str:
    """Request-level CSRF checks (before any lookup). Returns the token on success.

    1. the header and cookie tokens are both present and equal (constant time);
    2. ``Origin``, if sent, is in the allowlist;
    3. ``Sec-Fetch-Site``, if sent, is same-origin, same-site or none.
    """
    if not header_token or not cookie_token:
        raise CsrfError(CsrfFailure.MISSING)
    if not hmac.compare_digest(header_token.encode(), cookie_token.encode()):
        raise CsrfError(CsrfFailure.MISMATCH)
    if origin is not None and origin not in allowed_origins:
        raise CsrfError(CsrfFailure.ORIGIN)
    if sec_fetch_site is not None and sec_fetch_site.lower() not in _ALLOWED_FETCH_SITES:
        raise CsrfError(CsrfFailure.FETCH_SITE)
    return header_token
