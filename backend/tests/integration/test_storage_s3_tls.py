"""Finding F-6: the application's document-store and ledger clients over HTTPS, against the real
SeaweedFS test container behind a loopback TLS front (``tests/tls_support.py``), plus the Qdrant
client as a cross-check. Throwaway certificates; nothing leaves 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import SSLError

from nexus.core.storage import S3ObjectStorage
from nexus.core.vectorstore import create_qdrant_client
from tests.conftest import build_settings
from tests.integration.conftest import QdrantServer, S3Info, qdrant_settings, s3_settings
from tests.tls_support import TlsCerts, TlsFront, write_certs


def _address(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    assert parts.hostname
    assert parts.port
    return parts.hostname, parts.port


@pytest.fixture
def certs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TlsCerts:
    certs = write_certs(tmp_path)
    monkeypatch.setenv("AWS_CA_BUNDLE", str(certs.ca))  # botocore: the only trusted CA
    return certs


@pytest.fixture
def front_for(certs: TlsCerts, s3: S3Info) -> Iterator[Callable[[str], TlsFront]]:
    fronts: list[TlsFront] = []

    def make(cert: str) -> TlsFront:
        front = TlsFront(certs, cert, _address(s3.endpoint_url))
        fronts.append(front)
        return front

    yield make
    for front in fronts:
        front.close()


def _document_store(s3: S3Info, endpoint: str) -> S3ObjectStorage:
    return S3ObjectStorage.from_settings(s3_settings(s3, s3_endpoint_url=endpoint))


def _ledger(s3: S3Info, endpoint: str) -> S3ObjectStorage:
    return S3ObjectStorage.ledger_from_settings(
        s3_settings(
            s3,
            retention_ledger_bucket=s3.ledger_bucket,
            retention_ledger_access_key_id=s3.ledger_access_key,
            retention_ledger_secret_access_key=s3.ledger_secret_key,
            retention_ledger_endpoint_url=endpoint,
        )
    )


async def _exists_plain(storage: S3ObjectStorage, key: str) -> bool:
    async with storage:
        return await storage.exists(key)


def test_correct_host_name_document_store_round_trip(
    s3: S3Info, front_for: Callable[[str], TlsFront]
) -> None:
    front = front_for("good")
    key, data = f"f6/{secrets.token_hex(6)}", secrets.token_bytes(4096)

    async def go() -> None:
        async with _document_store(s3, front.url()) as store:
            await store.put(key, data, content_type="application/octet-stream")
            assert await store.get(key) == data
            info = await store.head(key)
            assert info is not None
            assert info.size == len(data)
            await store.delete(key)
            assert not await store.exists(key)

    asyncio.run(go())
    assert front.handshakes >= 1
    assert front.failures == 0


def test_correct_host_name_ledger_write_and_read_back(
    s3: S3Info, front_for: Callable[[str], TlsFront]
) -> None:
    """The deletion ledger's own client: written bytes read back byte for byte over HTTPS."""
    front = front_for("good")
    key = f"f6/{secrets.token_hex(6)}.json"
    data = b'{"v": 1, "kind": "f6-probe", "nonce": "' + secrets.token_hex(16).encode() + b'"}'

    async def go() -> bytes:
        async with _ledger(s3, front.url()) as ledger:
            await ledger.put(key, data, content_type="application/json")
            return await ledger.get(key)

    back = asyncio.run(go())
    assert hashlib.sha256(back).hexdigest() == hashlib.sha256(data).hexdigest()
    assert back == data
    assert asyncio.run(_exists_plain(_ledger(s3, s3.endpoint_url), key))  # really stored


@pytest.mark.parametrize("cert", ["wrong", "rogue"])
@pytest.mark.parametrize("which", ["document-store", "ledger"])
def test_a_bad_certificate_is_refused_and_nothing_is_written(
    s3: S3Info, front_for: Callable[[str], TlsFront], cert: str, which: str
) -> None:
    front = front_for(cert)
    make = _document_store if which == "document-store" else _ledger
    key = f"f6/{secrets.token_hex(6)}"

    async def go() -> None:
        async with make(s3, front.url()) as store:
            with pytest.raises(SSLError, match="SSL validation failed"):
                await store.put(key, b"must not arrive", content_type="text/plain")
            with pytest.raises(SSLError):
                await store.get(key)
            with pytest.raises(SSLError):
                await store.head(key)

    asyncio.run(go())
    assert front.handshakes == 0
    assert front.failures >= 1
    # Ground truth over the plain internal endpoint: the object was never written.
    assert not asyncio.run(_exists_plain(make(s3, s3.endpoint_url), key))


def test_an_ip_address_not_in_the_certificate_is_refused(
    s3: S3Info, front_for: Callable[[str], TlsFront]
) -> None:
    front = front_for("good")  # SAN localhost only

    async def go() -> None:
        async with _ledger(s3, front.url("127.0.0.1")) as ledger:
            with pytest.raises(SSLError):
                await ledger.check()

    asyncio.run(go())
    assert front.handshakes == 0


@pytest.mark.parametrize(("cert", "accepted"), [("good", True), ("wrong", False)])
def test_the_qdrant_client_verifies_the_host_name(
    qdrant: QdrantServer,
    certs: TlsCerts,
    monkeypatch: pytest.MonkeyPatch,
    cert: str,
    accepted: bool,
) -> None:
    """Cross-check of the other TLS client (httpx): not affected by F-6."""
    monkeypatch.setenv("SSL_CERT_FILE", str(certs.ca))  # httpx: the only trusted CA
    with TlsFront(certs, cert, _address(qdrant.url)) as front:
        settings = build_settings(**qdrant_settings(qdrant, "admin", qdrant_url=front.url()))

        async def go() -> None:
            client = create_qdrant_client(settings)
            try:
                await client.get_collections()
            finally:
                await client.close()

        if accepted:
            asyncio.run(go())
            assert front.handshakes >= 1
        else:
            with pytest.raises(Exception, match=r"(?i)certificate|ssl|hostname"):
                asyncio.run(go())
            assert front.handshakes == 0
