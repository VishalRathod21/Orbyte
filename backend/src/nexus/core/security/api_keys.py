"""API-key format, generation and hashing (ADR-0012).

Format: ``nx_live_<prefix>_<secret>``
* prefix: 12 alphanumeric characters, unique, stored in clear (used for the pre-auth lookup and
  shown in listings);
* secret: 256-bit random value (43 URL-safe base64 characters), never stored.

Only ``sha256(full_key)`` is stored. Keys are high-entropy, so a fast hash is appropriate.
Comparison is constant-time.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import string
from dataclasses import dataclass, field
from typing import Final

KEY_PREFIX: Final = "nx_live_"
_KEY_RE: Final = re.compile(r"^nx_live_([A-Za-z0-9]{12})_([A-Za-z0-9_-]{43})$")
_ALPHANUM: Final = string.ascii_letters + string.digits


class InvalidApiKeyError(ValueError):
    """Malformed API key. The message never contains the key."""


@dataclass(frozen=True, slots=True)
class GeneratedApiKey:
    full_key: str = field(repr=False)  # shown to the user exactly once
    prefix: str
    digest: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ParsedApiKey:
    prefix: str
    digest: bytes = field(repr=False)


def _digest(full_key: str) -> bytes:
    return hashlib.sha256(full_key.encode("ascii")).digest()


def generate_api_key() -> GeneratedApiKey:
    prefix = "".join(secrets.choice(_ALPHANUM) for _ in range(12))
    full_key = f"{KEY_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    return GeneratedApiKey(full_key=full_key, prefix=prefix, digest=_digest(full_key))


def parse_api_key(presented: str) -> ParsedApiKey:
    if not isinstance(presented, str):
        raise InvalidApiKeyError("malformed API key")
    match = _KEY_RE.match(presented.strip())
    if match is None:
        raise InvalidApiKeyError("malformed API key")
    return ParsedApiKey(prefix=match.group(1), digest=_digest(presented.strip()))


def digests_match(stored: bytes, presented: bytes) -> bool:
    return hmac.compare_digest(stored, presented)
