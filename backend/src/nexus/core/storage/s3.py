"""S3 implementation of :class:`ObjectStorage` (AWS S3, MinIO, or any S3-compatible service)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack
from typing import Any, Self

import aioboto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from nexus.core.config import Settings
from nexus.core.storage.base import ObjectInfo, ObjectNotFoundError, StorageError, validate_key

_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}


def _is_not_found(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code")) in _NOT_FOUND_CODES


class S3ObjectStorage:
    """Holds one long-lived S3 client for data operations and one for presigning.

    Use as an async context manager (or call :meth:`open` / :meth:`close`). A separate presign
    client lets presigned URLs target a public endpoint (e.g. ``localhost:9000``) while the app
    talks to an internal one (e.g. ``minio:9000``). Presigning is offline (no network call).
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        endpoint_url: str | None = None,
        public_endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        force_path_style: bool = True,
        default_presign_ttl: int = 900,
    ) -> None:
        self.bucket = bucket
        self._region = region
        self._endpoint_url = endpoint_url
        self._public_endpoint_url = public_endpoint_url or endpoint_url
        self._session = aioboto3.Session(
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
        )
        self._boto_config = BotoConfig(
            signature_version="s3v4",
            s3={"addressing_style": "path" if force_path_style else "auto"},
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=5,
            read_timeout=30,
        )
        self._default_ttl = default_presign_ttl
        self._stack: AsyncExitStack | None = None
        self._client: Any = None
        self._presign_client: Any = None

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            public_endpoint_url=settings.s3_public_endpoint_url,
            access_key_id=(
                settings.s3_access_key_id.get_secret_value() if settings.s3_access_key_id else None
            ),
            secret_access_key=(
                settings.s3_secret_access_key.get_secret_value()
                if settings.s3_secret_access_key
                else None
            ),
            force_path_style=settings.s3_force_path_style,
            default_presign_ttl=settings.s3_presign_ttl_seconds,
        )

    # ------------------------------------------------------------------ lifecycle
    async def open(self) -> None:
        if self._stack is not None:
            return
        stack = AsyncExitStack()
        try:
            self._client = await stack.enter_async_context(
                self._session.client(
                    "s3", endpoint_url=self._endpoint_url, config=self._boto_config
                )
            )
            self._presign_client = await stack.enter_async_context(
                self._session.client(
                    "s3", endpoint_url=self._public_endpoint_url, config=self._boto_config
                )
            )
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack

    async def close(self) -> None:
        if self._stack is not None:
            stack, self._stack = self._stack, None
            self._client = self._presign_client = None
            await stack.aclose()

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _require_client(self) -> Any:
        if self._client is None:
            raise StorageError("S3ObjectStorage is not open")
        return self._client

    # ------------------------------------------------------------------ operations
    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectInfo:
        validate_key(key)
        client = self._require_client()
        try:
            resp = await client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                Metadata=dict(metadata or {}),
            )
        except ClientError as exc:
            raise StorageError(f"put failed for {key}") from exc
        return ObjectInfo(
            key=key,
            size=len(data),
            content_type=content_type,
            etag=str(resp.get("ETag", "")).strip('"'),
            metadata=dict(metadata or {}),
        )

    async def get(self, key: str) -> bytes:
        validate_key(key)
        client = self._require_client()
        try:
            resp = await client.get_object(Bucket=self.bucket, Key=key)
            body = resp["Body"]  # aiobotocore StreamingBody; context manager releases the conn
            async with body:
                data: bytes = await body.read()
        except ClientError as exc:
            if _is_not_found(exc):
                raise ObjectNotFoundError(key) from exc
            raise StorageError(f"get failed for {key}") from exc
        return data

    async def stream(self, key: str, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        validate_key(key)
        client = self._require_client()
        try:
            resp = await client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                raise ObjectNotFoundError(key) from exc
            raise StorageError(f"stream failed for {key}") from exc
        body = resp["Body"]
        async with body:
            async for chunk in body.iter_chunks(chunk_size):
                yield chunk

    async def head(self, key: str) -> ObjectInfo | None:
        validate_key(key)
        client = self._require_client()
        try:
            resp = await client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                return None
            raise StorageError(f"head failed for {key}") from exc
        return ObjectInfo(
            key=key,
            size=int(resp["ContentLength"]),
            content_type=str(resp.get("ContentType", "application/octet-stream")),
            etag=str(resp.get("ETag", "")).strip('"'),
            last_modified=resp.get("LastModified"),
            metadata=dict(resp.get("Metadata", {})),
        )

    async def exists(self, key: str) -> bool:
        return await self.head(key) is not None

    async def delete(self, key: str) -> None:
        validate_key(key)
        client = self._require_client()
        try:
            await client.delete_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if not _is_not_found(exc):
                raise StorageError(f"delete failed for {key}") from exc

    async def presigned_get_url(self, key: str, *, expires_in: int | None = None) -> str:
        validate_key(key)
        if self._presign_client is None:
            raise StorageError("S3ObjectStorage is not open")
        url: str = await self._presign_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_in or self._default_ttl,
        )
        return url

    async def presigned_put_url(
        self, key: str, *, content_type: str, expires_in: int | None = None
    ) -> str:
        """Presigned PUT bound to a content type. Note: S3 presigned PUT cannot enforce a maximum
        size; callers needing size limits must verify with :meth:`head` after upload (M3)."""
        validate_key(key)
        if self._presign_client is None:
            raise StorageError("S3ObjectStorage is not open")
        url: str = await self._presign_client.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=expires_in or self._default_ttl,
        )
        return url

    async def check(self) -> None:
        client = self._require_client()
        try:
            await client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            raise StorageError(f"bucket not reachable: {self.bucket}") from exc
