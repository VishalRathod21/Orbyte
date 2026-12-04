"""Finding F-6: every S3 client built by ``S3ObjectStorage`` verifies the TLS host name.

aiobotocore 2.25.1 verified the certificate chain but not the host name (its TLS context comes
from botocore's ``create_urllib3_context()``, which leaves ``check_hostname`` off for urllib3).
These tests use the application's own client against loopback HTTPS fronts with throwaway
certificates (``tests/tls_support.py``); nothing leaves 127.0.0.1.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import SSLError

from nexus.core.storage import S3ObjectStorage
from nexus.core.storage.s3 import HostnameVerifyingSession
from tests.conftest import build_settings
from tests.tls_support import TlsCerts, TlsFront, stub_s3, write_certs

LEDGER: dict[str, Any] = {
    "retention_ledger_bucket": "nexus-ledger",
    "retention_ledger_access_key_id": "ledger-access",
    "retention_ledger_secret_access_key": "ledger-secret",
}


@pytest.fixture
def certs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TlsCerts:
    certs = write_certs(tmp_path)
    monkeypatch.setenv("AWS_CA_BUNDLE", str(certs.ca))  # the only CA the clients trust
    return certs


@pytest.fixture
def backend() -> Iterator[tuple[str, int]]:
    with stub_s3() as address:
        yield address


def _storage(endpoint: str) -> S3ObjectStorage:
    return S3ObjectStorage(
        bucket="nexus-test",
        region="us-east-1",
        endpoint_url=endpoint,
        access_key_id="test-access",
        secret_access_key="test-secret",
    )


async def _check(storage: S3ObjectStorage) -> None:
    async with storage:
        await storage.check()


# (certificate the front presents, host name the client connects to, accepted?)
CASES = [
    pytest.param("good", "localhost", True, id="trusted-ca-correct-host"),
    pytest.param("wrong", "localhost", False, id="trusted-ca-wrong-host"),
    pytest.param("rogue", "localhost", False, id="untrusted-ca"),
    pytest.param("good", "127.0.0.1", False, id="ip-address-not-in-certificate"),
    pytest.param("ip", "127.0.0.1", True, id="ip-address-in-certificate"),
]


@pytest.mark.parametrize(("cert", "host", "accepted"), CASES)
async def test_the_s3_client_verifies_chain_and_host_name(
    certs: TlsCerts, backend: tuple[str, int], cert: str, host: str, accepted: bool
) -> None:
    with TlsFront(certs, cert, backend) as front:
        if accepted:
            await _check(_storage(front.url(host)))
            assert front.handshakes >= 1
        else:
            with pytest.raises(SSLError, match="SSL validation failed"):
                await _check(_storage(front.url(host)))
            assert front.handshakes == 0
            assert front.failures >= 1


@pytest.mark.parametrize(("cert", "accepted"), [("good", True), ("wrong", False), ("rogue", False)])
async def test_the_ledger_and_document_clients_from_settings_verify(
    certs: TlsCerts, backend: tuple[str, int], cert: str, accepted: bool
) -> None:
    """The constructors the application uses: the document store and the deletion ledger."""
    with TlsFront(certs, cert, backend) as front:
        settings = build_settings(
            s3_endpoint_url=front.url(), retention_ledger_endpoint_url=front.url(), **LEDGER
        )
        for storage in (
            S3ObjectStorage.from_settings(settings),
            S3ObjectStorage.ledger_from_settings(settings),
        ):
            if accepted:
                await _check(storage)
            else:
                with pytest.raises(SSLError):
                    await _check(storage)


async def test_a_plain_http_endpoint_is_unaffected(backend: tuple[str, int]) -> None:
    host, port = backend
    await _check(_storage(f"http://{host}:{port}"))


async def test_every_client_connection_pool_requires_the_host_name(
    certs: TlsCerts, backend: tuple[str, int]
) -> None:
    """Regression guard for an aiobotocore upgrade: inspect the TLS context actually handed to
    aiohttp's connection pool, for every client ``S3ObjectStorage`` opens (data and presign, for
    both the document store and the ledger). Fails if aiobotocore stops calling
    ``_get_ssl_context`` or drops ``http_session_cls``."""
    with TlsFront(certs, "good", backend) as front:
        settings = build_settings(
            s3_endpoint_url=front.url(), retention_ledger_endpoint_url=front.url(), **LEDGER
        )
        test_ca = {("commonName", "Nexus F-6 test CA")}
        for storage in (
            S3ObjectStorage.from_settings(settings),
            S3ObjectStorage.ledger_from_settings(settings),
        ):
            async with storage:
                for client in (storage._client, storage._presign_client):
                    session = client._endpoint.http_session
                    assert isinstance(session, HostnameVerifyingSession)
                    connector = session._create_connector(None)
                    try:
                        context = connector._ssl
                        assert isinstance(context, ssl.SSLContext)
                        assert context.verify_mode == ssl.CERT_REQUIRED
                        assert context.check_hostname is True
                        # The configured CA bundle is still loaded (AWS_CA_BUNDLE).
                        subjects = [
                            {pair for rdn in ca["subject"] for pair in rdn}
                            for ca in context.get_ca_certs()
                        ]
                        assert test_ca in subjects
                    finally:
                        await connector.close()
