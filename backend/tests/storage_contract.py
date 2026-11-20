"""Behavioural contract every ObjectStorage implementation must satisfy.

Subclass and provide a ``storage`` fixture. Run against the in-memory fake (unit) and against real
MinIO (integration) so the fake can't silently drift from S3 semantics.
"""

from __future__ import annotations

import uuid

import pytest

from nexus.core.storage import InvalidObjectKeyError, ObjectNotFoundError, ObjectStorage


def _key(suffix: str = "original") -> str:
    return f"tenants/{uuid.uuid4()}/documents/{uuid.uuid4()}/v1/{suffix}"


class ObjectStorageContract:
    async def test_satisfies_protocol(self, storage: ObjectStorage) -> None:
        assert isinstance(storage, ObjectStorage)

    async def test_put_get_roundtrip(self, storage: ObjectStorage) -> None:
        key = _key()
        payload = b"%PDF-1.7 fake \x00\x01 bytes"
        info = await storage.put(
            key, payload, content_type="application/pdf", metadata={"source": "test"}
        )
        assert info.key == key
        assert info.size == len(payload)
        assert info.etag
        assert await storage.get(key) == payload

    async def test_head_returns_metadata(self, storage: ObjectStorage) -> None:
        key = _key()
        await storage.put(key, b"hello", content_type="text/plain", metadata={"origin": "unit"})
        info = await storage.head(key)
        assert info is not None
        assert info.size == 5
        assert info.content_type == "text/plain"
        assert info.metadata.get("origin") == "unit"

    async def test_head_missing_returns_none(self, storage: ObjectStorage) -> None:
        assert await storage.head(_key()) is None
        assert await storage.exists(_key()) is False

    async def test_get_missing_raises_not_found(self, storage: ObjectStorage) -> None:
        with pytest.raises(ObjectNotFoundError):
            await storage.get(_key())

    async def test_overwrite_replaces_content(self, storage: ObjectStorage) -> None:
        key = _key()
        await storage.put(key, b"v1")
        await storage.put(key, b"version-2")
        assert await storage.get(key) == b"version-2"

    async def test_stream_yields_all_chunks(self, storage: ObjectStorage) -> None:
        key = _key()
        payload = bytes(range(256)) * 40  # 10 KiB
        await storage.put(key, payload)
        chunks = [c async for c in storage.stream(key, chunk_size=1000)]
        assert b"".join(chunks) == payload
        assert len(chunks) >= 2

    async def test_stream_missing_raises_not_found(self, storage: ObjectStorage) -> None:
        with pytest.raises(ObjectNotFoundError):
            async for _ in storage.stream(_key()):
                pass

    async def test_delete_is_idempotent(self, storage: ObjectStorage) -> None:
        key = _key()
        await storage.put(key, b"x")
        await storage.delete(key)
        assert await storage.exists(key) is False
        await storage.delete(key)  # second delete must not raise

    async def test_presigned_urls_reference_key(self, storage: ObjectStorage) -> None:
        key = _key()
        get_url = await storage.presigned_get_url(key, expires_in=60)
        put_url = await storage.presigned_put_url(key, content_type="text/plain", expires_in=60)
        assert key in get_url
        assert key in put_url

    @pytest.mark.parametrize("bad_key", ["", "/abs", "a/../b", "a//b", "trailing/", "sp ace"])
    async def test_invalid_keys_rejected(self, storage: ObjectStorage, bad_key: str) -> None:
        with pytest.raises(InvalidObjectKeyError):
            await storage.put(bad_key, b"x")

    async def test_check_succeeds(self, storage: ObjectStorage) -> None:
        await storage.check()
