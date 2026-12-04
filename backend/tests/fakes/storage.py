"""In-memory ObjectStorage for unit tests ONLY. Never used by the application."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime

from nexus.core.storage import ObjectInfo, ObjectNotFoundError, validate_key


class InMemoryObjectStorage:
    def __init__(self, bucket: str = "fake") -> None:
        self.bucket = bucket
        self._objects: dict[str, tuple[bytes, ObjectInfo]] = {}

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectInfo:
        validate_key(key)
        info = ObjectInfo(
            key=key,
            size=len(data),
            content_type=content_type,
            etag=hashlib.md5(data, usedforsecurity=False).hexdigest(),
            last_modified=datetime.now(UTC),
            metadata=dict(metadata or {}),
        )
        self._objects[key] = (bytes(data), info)
        return info

    async def get(self, key: str) -> bytes:
        validate_key(key)
        try:
            return self._objects[key][0]
        except KeyError:
            raise ObjectNotFoundError(key) from None

    async def stream(self, key: str, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        data = await self.get(key)
        for i in range(0, len(data), chunk_size):
            yield data[i : i + chunk_size]

    async def head(self, key: str) -> ObjectInfo | None:
        validate_key(key)
        entry = self._objects.get(key)
        return entry[1] if entry else None

    async def exists(self, key: str) -> bool:
        return await self.head(key) is not None

    async def delete(self, key: str) -> None:
        validate_key(key)
        self._objects.pop(key, None)

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self._objects if k.startswith(prefix))

    async def presigned_get_url(self, key: str, *, expires_in: int | None = None) -> str:
        validate_key(key)
        return f"memory://{self.bucket}/{key}?op=get&expires={expires_in or 900}"

    async def presigned_put_url(
        self, key: str, *, content_type: str, expires_in: int | None = None
    ) -> str:
        validate_key(key)
        return f"memory://{self.bucket}/{key}?op=put&expires={expires_in or 900}"

    async def check(self) -> None:
        return None
