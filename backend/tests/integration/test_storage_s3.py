"""ObjectStorage contract against a real S3-compatible server (SeaweedFS)."""

from __future__ import annotations

import asyncio
import urllib.request
from collections.abc import AsyncIterator

import pytest

from nexus.core.storage import S3ObjectStorage, StorageError
from tests.integration.conftest import S3Info, s3_settings
from tests.storage_contract import ObjectStorageContract


def _http_get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - test-controlled URL
        data: bytes = resp.read()
        return data


def _http_put(url: str, data: bytes, content_type: str) -> int:
    req = urllib.request.Request(  # noqa: S310 - test-controlled URL
        url, data=data, method="PUT", headers={"Content-Type": content_type}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
        status: int = resp.status
        return status


class TestS3StorageContract(ObjectStorageContract):
    @pytest.fixture
    async def storage(self, s3: S3Info) -> AsyncIterator[S3ObjectStorage]:
        async with S3ObjectStorage.from_settings(s3_settings(s3)) as storage:
            yield storage


async def test_presigned_get_downloads_object(s3: S3Info) -> None:
    async with S3ObjectStorage.from_settings(s3_settings(s3)) as storage:
        await storage.put("presign/get-test", b"presigned-bytes", content_type="text/plain")
        url = await storage.presigned_get_url("presign/get-test", expires_in=60)
    assert await asyncio.to_thread(_http_get, url) == b"presigned-bytes"


async def test_presigned_put_uploads_object(s3: S3Info) -> None:
    async with S3ObjectStorage.from_settings(s3_settings(s3)) as storage:
        url = await storage.presigned_put_url("presign/put-test", content_type="text/plain")
        status = await asyncio.to_thread(_http_put, url, b"uploaded-by-client", "text/plain")
        assert status == 200
        assert await storage.get("presign/put-test") == b"uploaded-by-client"


async def test_wrong_credentials_are_rejected(s3: S3Info) -> None:
    settings = s3_settings(s3, s3_secret_access_key="definitely-wrong")
    async with S3ObjectStorage.from_settings(settings) as storage:
        with pytest.raises(StorageError):
            await storage.put("auth/should-fail", b"x")


async def test_check_fails_for_missing_bucket(s3: S3Info) -> None:
    async with S3ObjectStorage.from_settings(s3_settings(s3, s3_bucket="no-such-bucket")) as st:
        with pytest.raises(StorageError):
            await st.check()


async def test_large_object_streams_in_chunks(s3: S3Info) -> None:
    payload = b"0123456789abcdef" * (6 * 1024 * 1024 // 16)  # 6 MiB
    async with S3ObjectStorage.from_settings(s3_settings(s3)) as storage:
        await storage.put("large/object", payload)
        size = 0
        chunks = 0
        async for chunk in storage.stream("large/object", chunk_size=1024 * 1024):
            size += len(chunk)
            chunks += 1
        assert size == len(payload)
        assert chunks >= 6
