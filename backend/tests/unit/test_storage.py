from __future__ import annotations

import pytest

from nexus.core.storage import InvalidObjectKeyError, S3ObjectStorage, StorageError, validate_key
from tests.conftest import build_settings
from tests.fakes.storage import InMemoryObjectStorage
from tests.storage_contract import ObjectStorageContract


class TestInMemoryStorageContract(ObjectStorageContract):
    @pytest.fixture
    def storage(self) -> InMemoryObjectStorage:
        return InMemoryObjectStorage()


@pytest.mark.parametrize(
    "key",
    [
        "tenants/0b6c/documents/1f2e/v1/original",
        "a",
        "with-dash_and.dot/x=1/y+z@v",
    ],
)
def test_validate_key_accepts(key: str) -> None:
    assert validate_key(key) == key


@pytest.mark.parametrize(
    "key",
    ["", "/a", "a/", "a//b", "./a", "a/./b", "../a", "a/..", "a b", "a\\b", "ä/b", "x" * 1025],
)
def test_validate_key_rejects(key: str) -> None:
    with pytest.raises(InvalidObjectKeyError):
        validate_key(key)


async def test_s3_storage_requires_open() -> None:
    storage = S3ObjectStorage.from_settings(build_settings())
    with pytest.raises(StorageError, match="not open"):
        await storage.get("a/b")


async def test_s3_presign_uses_public_endpoint_without_network() -> None:
    """Presigning is offline: works with an unreachable endpoint and targets the public URL."""
    settings = build_settings(
        s3_endpoint_url="http://minio.internal:9000",
        s3_public_endpoint_url="http://localhost:9000",
    )
    async with S3ObjectStorage.from_settings(settings) as storage:
        url = await storage.presigned_get_url("tenants/t1/doc", expires_in=60)
    assert url.startswith("http://localhost:9000/nexus-test/tenants/t1/doc?")
    assert "X-Amz-Expires=60" in url
    assert "X-Amz-Signature=" in url


async def test_s3_client_strips_expect_100_continue() -> None:
    """Backblaze B2 stalls on botocore's default ``Expect: 100-continue`` header."""
    from types import SimpleNamespace

    async with S3ObjectStorage.from_settings(build_settings()) as storage:
        req = SimpleNamespace(headers={"Content-Type": "text/plain", "Expect": "100-continue"})
        await storage._require_client().meta.events.emit("before-send.s3.PutObject", request=req)
    assert "Expect" not in req.headers
    assert req.headers["Content-Type"] == "text/plain"
