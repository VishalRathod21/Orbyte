# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Finding F-6: a document purge whose deletion ledger is reached over HTTPS.

The ledger client is the application's own (``S3ObjectStorage.ledger_from_settings``) pointed at
a loopback TLS front (``tests/tls_support.py``) in front of the SeaweedFS test container. With a
certificate for another host name, or from an untrusted CA, the ledger write is refused, so the
purge fails safe: no durable intent, no intent in the ledger, and the chunks, vectors and stored
object are all still there. With the correct certificate the same purge completes and its intent
is in the ledger. Disposable containers only (``assert_disposable``).
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from nexus.core.container import Container
from nexus.core.purge_db import create_purge_database
from nexus.core.storage import S3ObjectStorage
from nexus.modules.retention.purger import DocumentPurger, PurgeOutcome
from tests.integration.conftest import PostgresInfo, QdrantServer, S3Info
from tests.integration.mgmt_support import Org, new_org
from tests.integration.retention_support import (
    PROCESS,
    assert_disposable,
    physical,
    purge_settings,
    sql,
)
from tests.integration.test_documents_ingestion import (  # noqa: F401 - shared fixture
    upload,
    worker_app,
)
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    _release_result_subscriptions,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)
from tests.integration.test_retention_ledger_durability import (
    _doc_with_vectors,
    _durable_rows,
    _intents,
)
from tests.tls_support import TlsCerts, TlsFront, write_certs


@pytest.fixture(scope="module", autouse=True)
def _disposable(migrated_postgres: PostgresInfo) -> None:
    assert_disposable(migrated_postgres)


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


@pytest.fixture
def certs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TlsCerts:
    certs = write_certs(tmp_path)
    monkeypatch.setenv("AWS_CA_BUNDLE", str(certs.ca))  # the only CA the ledger client trusts
    return certs


def _front(certs: TlsCerts, cert: str, s3: S3Info) -> TlsFront:
    parts = urlsplit(s3.endpoint_url)
    assert parts.hostname
    assert parts.port
    return TlsFront(certs, cert, (parts.hostname, parts.port))


def _purge_over_https(
    pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, tenant: uuid.UUID, doc: str, ledger: str
) -> PurgeOutcome:
    """The purge as the retention worker runs it, with the ledger endpoint set to ``ledger``."""

    async def go() -> PurgeOutcome:
        settings = purge_settings(pg, s3, qdrant, retention_ledger_endpoint_url=ledger)
        container = await Container.create(settings)
        db = create_purge_database(settings)
        store = S3ObjectStorage.ledger_from_settings(settings)
        try:
            await store.open()
            purger = DocumentPurger(
                db, container.storage, container.vectors, ledger=store, process=PROCESS
            )
            return await purger.purge(tenant, uuid.UUID(doc))
        finally:
            await store.close()
            await db.dispose()
            await container.aclose()

    return asyncio.run(go())


@pytest.mark.parametrize("cert", ["wrong", "rogue"])
def test_a_bad_ledger_certificate_prevents_the_purge(
    cert: str,
    certs: TlsCerts,
    org: Org,
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
) -> None:
    pg = migrated_postgres
    doc = _doc_with_vectors(org, pg)
    before = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert before["chunks"] > 0
    assert before["object"]
    assert before["points"] > 0

    with _front(certs, cert, s3) as bad:
        outcome = _purge_over_https(pg, s3, qdrant, org.tenant_id, doc, bad.url())
        assert bad.handshakes == 0
        assert bad.failures >= 1
    assert (outcome.status, outcome.error_code) == ("failed", "ledger_unavailable")

    after = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (after["chunks"], after["object"], after["points"]) == (
        before["chunks"], True, before["points"],
    )  # fmt: skip
    assert after["purged_at"] is None
    assert _durable_rows(pg, doc) == 0
    assert _intents(s3, org.tenant_id, doc) == []  # nothing reached the ledger

    # The correct certificate: the same purge completes, with its intent in the ledger.
    sql(
        pg,
        "UPDATE retention_document_purges SET next_attempt_at = NULL WHERE document_id = $1",
        uuid.UUID(doc),
        replica=True,
    )
    with _front(certs, "good", s3) as good:
        outcome = _purge_over_https(pg, s3, qdrant, org.tenant_id, doc, good.url())
        assert good.handshakes >= 1
        assert good.failures == 0
    assert outcome.status == "purged"
    done = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (done["chunks"], done["object"], done["points"]) == (0, False, 0)
    assert done["purged_at"] is not None
    assert _durable_rows(pg, doc) == 1
    assert len(_intents(s3, org.tenant_id, doc)) == 1
