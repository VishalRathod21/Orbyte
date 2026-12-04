"""Ed25519 signing-key handling for JWT access tokens (ADR-0012).

Keys are exchanged as **base64-encoded PEM** so they fit in a single environment variable line:
- private: unencrypted PKCS#8 PEM block (protect it via the secret store)
- public:  SubjectPublicKeyInfo PEM block
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from dataclasses import dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

KID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class KeyFormatError(ValueError):
    """Raised for malformed or wrong-type key material. Messages never include key material."""


def _decode_pem(b64_pem: str, what: str) -> bytes:
    try:
        return base64.b64decode(b64_pem.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise KeyFormatError(f"{what} is not valid base64") from None


def load_ed25519_private_key(b64_pem: str) -> Ed25519PrivateKey:
    pem = _decode_pem(b64_pem, "JWT signing key")
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError):
        raise KeyFormatError(
            "JWT signing key is not an unencrypted PKCS#8 PEM private key"
        ) from None
    if not isinstance(key, Ed25519PrivateKey):
        raise KeyFormatError("JWT signing key must be an Ed25519 key")
    return key


def load_ed25519_public_key(b64_pem: str) -> Ed25519PublicKey:
    pem = _decode_pem(b64_pem, "JWT public key")
    try:
        key = serialization.load_pem_public_key(pem)
    except (ValueError, TypeError):
        raise KeyFormatError("JWT public key is not a PEM public key") from None
    if not isinstance(key, Ed25519PublicKey):
        raise KeyFormatError("JWT public key must be an Ed25519 key")
    return key


def validate_kid(kid: str) -> str:
    if not KID_PATTERN.match(kid):
        raise KeyFormatError("JWT key id must match [A-Za-z0-9._-]{1,64}")
    return kid


@dataclass(frozen=True, slots=True)
class GeneratedKeyPair:
    kid: str
    private_key_b64: str
    public_key_b64: str

    def __repr__(self) -> str:  # never render the private key
        return f"GeneratedKeyPair(kid={self.kid!r}, private_key_b64=<redacted>)"


def generate_ed25519_keypair(kid: str | None = None) -> GeneratedKeyPair:
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return GeneratedKeyPair(
        kid=validate_kid(kid or f"k-{secrets.token_hex(6)}"),
        private_key_b64=base64.b64encode(private_pem).decode("ascii"),
        public_key_b64=base64.b64encode(public_pem).decode("ascii"),
    )
