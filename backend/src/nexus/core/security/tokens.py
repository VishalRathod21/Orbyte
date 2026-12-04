"""Ed25519 (EdDSA) JWT signing and verification primitives (ADR-0012, plan §18.7).

* EdDSA only. The algorithm is pinned on both sides; a token whose header names any other
  algorithm (``none``, HS256 key-confusion, RS256, ...) is rejected before signature checks.
* ``kid`` is required and must be a key in the keyring: the active key or a previous public key
  still accepted during rotation (``NEXUS_JWT_PREVIOUS_PUBLIC_KEYS``).
* Header parameters that could redirect key resolution (``jku``, ``jwk``, ``x5u``, ``x5c``,
  ``x5t``) and ``crit`` are refused.
* Verification requires ``exp``, ``nbf``, ``iat``, ``iss``, ``aud``, ``sub``, ``jti`` and applies a
  small clock-skew leeway. Errors carry a stable reason code and never echo the token.

This module only signs and verifies. Issuing, refreshing and revoking tokens (sessions) belong to
the identity service in later steps.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Self

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from nexus.core.config import Settings
from nexus.core.security.keys import (
    load_ed25519_private_key,
    load_ed25519_public_key,
    validate_kid,
)

ALGORITHM: Final = "EdDSA"
MAX_TOKEN_LENGTH: Final = 4096
DEFAULT_LEEWAY_SECONDS: Final = 30
REQUIRED_CLAIMS: Final = ("exp", "nbf", "iat", "iss", "aud", "sub", "jti")
_FORBIDDEN_HEADERS: Final = frozenset({"jku", "jwk", "x5u", "x5c", "x5t", "x5t#S256", "crit"})


class TokenErrorReason(StrEnum):
    MALFORMED = "malformed"
    UNSUPPORTED_ALGORITHM = "unsupported_algorithm"
    UNKNOWN_KEY = "unknown_key"
    FORBIDDEN_HEADER = "forbidden_header"
    INVALID_SIGNATURE = "invalid_signature"
    EXPIRED = "expired"
    NOT_YET_VALID = "not_yet_valid"
    INVALID_CLAIMS = "invalid_claims"


class TokenVerificationError(Exception):
    """Verification failure. ``reason`` is safe to log; the token itself is never included."""

    def __init__(self, reason: TokenErrorReason) -> None:
        super().__init__(f"token rejected: {reason.value}")
        self.reason = reason


@dataclass(frozen=True, slots=True)
class _SigningKey:
    kid: str
    signer: Ed25519PrivateKey = field(repr=False)  # the active Ed25519 signing key


class JwtKeyring:
    """The active signing key plus every public key currently accepted for verification."""

    def __init__(
        self,
        *,
        active_kid: str,
        active_private_key: Ed25519PrivateKey,
        previous_public_keys: Mapping[str, Ed25519PublicKey] | None = None,
    ) -> None:
        validate_kid(active_kid)
        if not isinstance(active_private_key, Ed25519PrivateKey):
            raise TypeError("active signing key must be an Ed25519 private key")
        previous = dict(previous_public_keys or {})
        if active_kid in previous:
            raise ValueError("previous public keys must not contain the active key id")
        for kid, key in previous.items():
            validate_kid(kid)
            if not isinstance(key, Ed25519PublicKey):
                raise TypeError("previous verification keys must be Ed25519 public keys")
        self._signing = _SigningKey(active_kid, active_private_key)
        self._verification: dict[str, Ed25519PublicKey] = {
            active_kid: active_private_key.public_key(),
            **previous,
        }

    def __repr__(self) -> str:  # never render key material
        return f"JwtKeyring(active_kid={self.active_kid!r}, kids={sorted(self._verification)})"

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            active_kid=settings.jwt_key_id,
            active_private_key=load_ed25519_private_key(
                settings.jwt_signing_key.get_secret_value()
            ),
            previous_public_keys={
                kid: load_ed25519_public_key(pem)
                for kid, pem in settings.jwt_previous_public_keys.items()
            },
        )

    @property
    def active_kid(self) -> str:
        return self._signing.kid

    @property
    def verification_kids(self) -> frozenset[str]:
        return frozenset(self._verification)

    def public_key(self, kid: str) -> Ed25519PublicKey | None:
        return self._verification.get(kid)

    def jwks(self) -> dict[str, list[dict[str, str]]]:
        """Public JWKS document (RFC 8037 OKP keys). Contains no private material."""
        keys = []
        for kid in sorted(self._verification):
            raw = self._verification[kid].public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            x = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
            keys.append(
                {"kty": "OKP", "crv": "Ed25519", "x": x, "kid": kid, "use": "sig", "alg": ALGORITHM}
            )
        return {"keys": keys}

    # ------------------------------------------------------------------ sign / verify

    def sign(self, claims: Mapping[str, Any]) -> str:
        """Sign ``claims`` with the active key. Callers supply all claims explicitly."""
        missing = [c for c in REQUIRED_CLAIMS if c not in claims]
        if missing:
            raise ValueError(f"missing required claims: {missing}")
        return jwt.encode(
            dict(claims),
            self._signing.signer,
            algorithm=ALGORITHM,
            headers={"kid": self._signing.kid, "typ": "JWT"},
        )

    def verify(
        self,
        token: str,
        *,
        audience: str,
        issuer: str,
        leeway_seconds: int = DEFAULT_LEEWAY_SECONDS,
    ) -> dict[str, Any]:
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
            raise TokenVerificationError(TokenErrorReason.MALFORMED)
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise TokenVerificationError(TokenErrorReason.MALFORMED) from None
        if header.get("alg") != ALGORITHM:
            raise TokenVerificationError(TokenErrorReason.UNSUPPORTED_ALGORITHM)
        if _FORBIDDEN_HEADERS & set(header):
            raise TokenVerificationError(TokenErrorReason.FORBIDDEN_HEADER)
        kid = header.get("kid")
        key = self._verification.get(kid) if isinstance(kid, str) else None
        if key is None:
            raise TokenVerificationError(TokenErrorReason.UNKNOWN_KEY)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=[ALGORITHM],
                audience=audience,
                issuer=issuer,
                leeway=leeway_seconds,
                options={"require": list(REQUIRED_CLAIMS), "verify_signature": True},
            )
        except jwt.ExpiredSignatureError:
            raise TokenVerificationError(TokenErrorReason.EXPIRED) from None
        except jwt.ImmatureSignatureError:
            raise TokenVerificationError(TokenErrorReason.NOT_YET_VALID) from None
        except jwt.InvalidSignatureError:
            raise TokenVerificationError(TokenErrorReason.INVALID_SIGNATURE) from None
        except jwt.InvalidAlgorithmError:
            raise TokenVerificationError(TokenErrorReason.UNSUPPORTED_ALGORITHM) from None
        except jwt.DecodeError:
            raise TokenVerificationError(TokenErrorReason.MALFORMED) from None
        except jwt.PyJWTError:
            raise TokenVerificationError(TokenErrorReason.INVALID_CLAIMS) from None
        return claims


# ---------------------------------------------------------------------------- access-token claims


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    """Typed access-token claims (ADR-0012). Deliberately carries NO roles or permissions:
    authorization is resolved from the database on every request (decision D4)."""

    subject: uuid.UUID  # sub: user id
    tenant_id: uuid.UUID  # tid
    session_id: uuid.UUID  # sid
    token_id: uuid.UUID  # jti
    issued_at: datetime
    expires_at: datetime

    @classmethod
    def new(
        cls,
        *,
        user_id: uuid.UUID,
        tenant_id: uuid.UUID,
        session_id: uuid.UUID,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> Self:
        issued = (now or datetime.now(UTC)).replace(microsecond=0)
        return cls(
            subject=user_id,
            tenant_id=tenant_id,
            session_id=session_id,
            token_id=uuid.uuid4(),
            issued_at=issued,
            expires_at=issued + timedelta(seconds=ttl_seconds),
        )

    def to_claims(self, *, issuer: str, audience: str) -> dict[str, Any]:
        iat = int(self.issued_at.timestamp())
        return {
            "iss": issuer,
            "aud": audience,
            "sub": str(self.subject),
            "tid": str(self.tenant_id),
            "sid": str(self.session_id),
            "jti": str(self.token_id),
            "iat": iat,
            "nbf": iat,
            "exp": int(self.expires_at.timestamp()),
        }

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any]) -> Self:
        try:
            return cls(
                subject=uuid.UUID(str(claims["sub"])),
                tenant_id=uuid.UUID(str(claims["tid"])),
                session_id=uuid.UUID(str(claims["sid"])),
                token_id=uuid.UUID(str(claims["jti"])),
                issued_at=datetime.fromtimestamp(int(claims["iat"]), UTC),
                expires_at=datetime.fromtimestamp(int(claims["exp"]), UTC),
            )
        except (KeyError, ValueError, TypeError):
            raise TokenVerificationError(TokenErrorReason.INVALID_CLAIMS) from None


class AccessTokenCodec:
    """Encodes/decodes access tokens with the configured issuer and audience."""

    def __init__(self, keyring: JwtKeyring, *, issuer: str, audience: str) -> None:
        self.keyring = keyring
        self.issuer = issuer
        self.audience = audience

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            JwtKeyring.from_settings(settings),
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
        )

    def encode(self, claims: AccessTokenClaims) -> str:
        return self.keyring.sign(claims.to_claims(issuer=self.issuer, audience=self.audience))

    def decode(self, token: str) -> AccessTokenClaims:
        raw = self.keyring.verify(token, audience=self.audience, issuer=self.issuer)
        return AccessTokenClaims.from_claims(raw)
