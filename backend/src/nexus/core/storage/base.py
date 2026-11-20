"""Object storage abstraction (S3-compatible).

Application code depends only on :class:`ObjectStorage`. Postgres stores object *keys* and metadata,
never file bytes. Tenant-scoped key prefixes are built server-side by the owning module (M3);
this layer only guarantees keys are well-formed.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

MAX_KEY_BYTES = 1024
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._=+@-]+$")


class StorageError(Exception):
    """Base class for storage failures."""


class ObjectNotFoundError(StorageError):
    def __init__(self, key: str) -> None:
        super().__init__(f"object not found: {key}")
        self.key = key


class InvalidObjectKeyError(StorageError, ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    key: str
    size: int
    content_type: str
    etag: str
    last_modified: datetime | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)


def validate_key(key: str) -> str:
    """Reject keys that could escape a prefix or behave inconsistently across S3 implementations.

    Rules: non-empty, <= 1024 bytes UTF-8, no leading/trailing ``/``, no empty, ``.`` or ``..``
    segments, and each segment limited to a conservative safe character set.
    """
    if not key or len(key.encode()) > MAX_KEY_BYTES:
        raise InvalidObjectKeyError("object key must be 1..1024 bytes")
    if key.startswith("/") or key.endswith("/"):
        raise InvalidObjectKeyError("object key must not start or end with '/'")
    for segment in key.split("/"):
        if segment in {"", ".", ".."}:
            raise InvalidObjectKeyError(f"invalid path segment in key: {segment!r}")
        if not _SEGMENT_RE.match(segment):
            raise InvalidObjectKeyError(f"unsupported characters in key segment: {segment!r}")
    return key


@runtime_checkable
class ObjectStorage(Protocol):
    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectInfo: ...

    async def get(self, key: str) -> bytes: ...

    def stream(self, key: str, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]: ...

    async def head(self, key: str) -> ObjectInfo | None: ...

    async def exists(self, key: str) -> bool: ...

    async def delete(self, key: str) -> None:
        """Idempotent: deleting a missing key is not an error."""

    async def presigned_get_url(self, key: str, *, expires_in: int | None = None) -> str: ...

    async def presigned_put_url(
        self, key: str, *, content_type: str, expires_in: int | None = None
    ) -> str: ...

    async def check(self) -> None:
        """Verify the backend and bucket are reachable (raise otherwise)."""
