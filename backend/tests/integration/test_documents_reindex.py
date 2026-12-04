"""G2.9: re-index recovery end to end (real PostgreSQL + RLS, Qdrant, RabbitMQ, worker).

Vectors are "lost" by deleting points straight from the throwaway test Qdrant with its admin key,
exactly what a Qdrant data loss looks like to Nexus. Recovery then runs through the production
path: ``POST /v1/documents/{id}/reindex`` or the raw tenant task, executed by the in-process worker
(``solo`` pool) with the deterministic fake embedder.
"""

from __future__ import annotations

import gc
import hashlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from celery import Celery
from fastapi.testclient import TestClient
from qdrant_client import models

from nexus.modules.documents.embeddings import EmbeddingError, FakeEmbedder
from nexus.modules.documents.ingestion import chunk_id
from tests.integration.auth_support import Infra
from tests.integration.conftest import PostgresInfo, QdrantServer, qdrant_settings
from tests.integration.gateway_support import superuser
from tests.integration.mgmt_support import Org, key_headers, new_org, org_client
from tests.integration.test_documents_ingestion import (
    COLLECTION,
    CONTENT,
    chunks,
    failing_upserts,
    infra,  # noqa: F401 - shared fixtures
    ingestion,
    points,
    send,
    upload,
    wait_for,
    wait_for_status,
    worker_app,  # noqa: F401
)
from tests.integration.test_documents_ingestion import (
    _release_result_subscriptions as _release,  # noqa: F401
)

REINDEX_TASK = "nexus.tenant.documents.reindex"


@pytest.fixture(autouse=True)
def _gc() -> Iterator[None]:
    yield
    gc.collect()


@pytest.fixture
def client(
    infra: Infra, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
) -> Iterator[TestClient]:  # fmt: skip
    with org_client(
        infra, raise_server_exceptions=False, **qdrant_settings(qdrant, "read_only")
    ) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


@pytest.fixture
def other(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "viewer"))


# ================================================================== helpers


def ready_document(
    org: Org, content: str = CONTENT, name: str = "plan.md", who: str = "member"
) -> str:
    document_id = upload(org, who, content=content, name=name)
    wait_for_status(org, document_id, "ready")
    return document_id


def lose_points(server: QdrantServer, document_id: str, *, keep: int = 0) -> None:
    """Delete a document's points from Qdrant (all, or all but the first ``keep``)."""
    client = server.client(server.admin_key)
    try:
        ids = sorted(str(p.id) for p in _scroll(client, document_id))
        drop = ids[keep:] if keep else ids
        client.delete(COLLECTION, points_selector=models.PointIdsList(points=drop), wait=True)
    finally:
        client.close()


def _scroll(client: Any, document_id: str) -> list[Any]:
    found, _ = client.scroll(
        COLLECTION,
        scroll_filter=models.Filter(must=[models.FieldCondition(
            key="document_id", match=models.MatchValue(value=document_id))]),
        limit=10_000, with_payload=True,
    )  # fmt: skip
    return list(found)


def status(org: Org, document_id: str, who: str = "viewer") -> dict[str, Any]:
    resp = org.get(f"/v1/documents/{document_id}/index-status", who)
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def wait_complete(org: Org, document_id: str) -> dict[str, Any]:
    result: dict[str, Any] = wait_for(
        lambda: (s := status(org, document_id))["state"] == "complete" and s, 60, "complete index"
    )
    return result


# ================================================================== recovery


async def test_lost_vectors_are_rebuilt_through_the_api(
    org: Org, qdrant: QdrantServer, migrated_postgres: PostgresInfo
) -> None:
    document_id = ready_document(org)
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    assert status(org, document_id)["state"] == "complete"
    lose_points(qdrant, document_id)
    lost = status(org, document_id)
    assert (lost["state"], lost["indexed_points"], lost["chunk_count"]) == (
        "missing",
        0,
        len(stored),
    )
    resp = org.post(f"/v1/documents/{document_id}/reindex", "member")
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"document_id": document_id, "queued": True}
    final = wait_complete(org, document_id)
    assert final["indexed_points"] == len(stored)
    restored = points(qdrant, org.tenant_id, document_id)
    assert {str(p.id) for p in restored} == {str(r["id"]) for r in stored}  # the stored chunk ids
    for p in restored:
        assert p.payload["tenant_id"] == str(org.tenant_id)
        assert "content" not in p.payload  # identifiers only, as at ingestion
    state = await ingestion(migrated_postgres, org.tenant_id, document_id)
    assert state is not None
    assert state["status"] == "ready"  # the ingestion record is untouched


async def test_partial_vectors_are_completed(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    total = len(await chunks(migrated_postgres, org.tenant_id, document_id))
    lose_points(qdrant, document_id, keep=1)
    assert status(org, document_id)["state"] == "partial"
    result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result == {"status": "reindexed", "chunks": total, "points_before": 1,
                      "points_after": total, "trust_level": "clean",
                      "screened": False}  # fmt: skip


def test_repeated_and_duplicate_reindexing_is_idempotent(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
) -> None:  # fmt: skip
    document_id = ready_document(org)
    before = {str(p.id) for p in points(qdrant, org.tenant_id, document_id)}
    results = [send(worker_app, REINDEX_TASK, org.tenant_id, document_id) for _ in range(3)]
    assert {r["status"] for r in results} == {"reindexed"}
    assert {(r["points_before"], r["points_after"]) for r in results} == {
        (len(before), len(before))
    }
    assert {str(p.id) for p in points(qdrant, org.tenant_id, document_id)} == before


def test_concurrent_requests_converge_to_one_complete_index(org: Org, qdrant: QdrantServer) -> None:
    document_id = ready_document(org)
    lose_points(qdrant, document_id)
    for _ in range(5):
        assert org.post(f"/v1/documents/{document_id}/reindex", "member").status_code == 202
    final = wait_complete(org, document_id)
    assert final["indexed_points"] == final["chunk_count"]
    assert len(points(qdrant, org.tenant_id, document_id)) == final["chunk_count"]


# ================================================================== isolation and eligibility


def test_another_workspace_can_neither_reindex_nor_inspect_a_document(
    org: Org, other: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
) -> None:  # fmt: skip
    document_id = ready_document(org)
    before = {str(p.id) for p in points(qdrant, org.tenant_id, document_id)}
    assert other.post(f"/v1/documents/{document_id}/reindex", "owner").status_code == 404
    assert other.get(f"/v1/documents/{document_id}/index-status", "viewer").status_code == 404
    # A forged message naming the other tenant cannot reach this document either (RLS).
    forged = send(worker_app, REINDEX_TASK, other.tenant_id, document_id)
    assert forged == {"status": "not_found"}
    assert {str(p.id) for p in points(qdrant, org.tenant_id, document_id)} == before


def test_a_deleted_document_is_never_reindexed(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
) -> None:  # fmt: skip
    document_id = ready_document(org)
    assert org.delete(f"/v1/documents/{document_id}", "member").status_code == 204
    wait_for(lambda: not points(qdrant, org.tenant_id, document_id), 60, "de-index")
    assert org.post(f"/v1/documents/{document_id}/reindex", "member").status_code == 404
    assert send(worker_app, REINDEX_TASK, org.tenant_id, document_id) == {
        "status": "skipped", "reason": "deleted",
    }  # fmt: skip
    assert points(qdrant, org.tenant_id, document_id) == []


def test_pending_and_failed_documents_are_not_made_searchable(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    service = org.client.app.state.documents  # type: ignore[attr-defined]
    dispatcher, service.dispatcher = service.dispatcher, None
    try:
        pending = upload(org, name="pending.md")
    finally:
        service.dispatcher = dispatcher
    with failing_upserts(monkeypatch, None):
        failed = upload(org, name="failed.md")
        wait_for_status(org, failed, "failed", timeout=90)
    for document_id, state in ((pending, "pending"), (failed, "failed")):
        resp = org.post(f"/v1/documents/{document_id}/reindex", "member")
        assert resp.status_code == 409
        assert resp.json()["code"] == "reindex_not_allowed"
        assert send(worker_app, REINDEX_TASK, org.tenant_id, document_id) == {
            "status": "skipped", "reason": f"ingestion_{state}",
        }  # fmt: skip
        assert points(qdrant, org.tenant_id, document_id) == []
        assert status(org, document_id)["state"] == "not_indexed"


# ================================================================== consistency and failures


@pytest.mark.parametrize(
    ("attribute", "value"), [("model_id", "fake-hash-v2"), ("dim", 32)], ids=["model", "dimension"]
)
def test_an_incompatible_embedder_refuses_to_mix_vectors(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, attribute: str, value: Any,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    lose_points(qdrant, document_id, keep=1)
    monkeypatch.setattr(FakeEmbedder, attribute, value)
    result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result == {"status": "failed", "error_code": "embedding_model_mismatch"}
    assert len(points(qdrant, org.tenant_id, document_id)) == 1  # nothing written


async def test_a_qdrant_outage_is_retried_then_recovers(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    total = len(await chunks(migrated_postgres, org.tenant_id, document_id))
    lose_points(qdrant, document_id)
    with failing_upserts(monkeypatch, 2) as calls:
        result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result["status"] == "reindexed"
    assert result["points_after"] == total
    assert len(calls) >= 3  # two failed attempts, then success


async def test_retry_exhaustion_is_reported_and_the_document_stays_ready(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    lose_points(qdrant, document_id)
    with failing_upserts(monkeypatch, None):
        result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result == {"status": "failed", "error_code": "vector_store_unavailable"}
    state = await ingestion(migrated_postgres, org.tenant_id, document_id)
    assert state is not None
    assert state["status"] == "ready"  # still eligible: re-index can simply be requested again
    assert send(worker_app, REINDEX_TASK, org.tenant_id, document_id)["status"] == "reindexed"


def test_an_embedding_failure_is_final_and_writes_nothing(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    lose_points(qdrant, document_id)

    def broken(self: Any, texts: Any) -> Any:
        raise EmbeddingError("simulated")

    monkeypatch.setattr(FakeEmbedder, "embed", broken)
    result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result == {"status": "failed", "error_code": "embedding_failed"}
    assert points(qdrant, org.tenant_id, document_id) == []


async def test_an_extra_stored_chunk_is_detected_not_skipped(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    lose_points(qdrant, document_id, keep=1)
    text = "an injected extra chunk"
    async with superuser(migrated_postgres) as conn:  # corruption outside the application
        await conn.execute(
            "INSERT INTO document_chunks (id, tenant_id, document_id, chunk_index, char_start, "
            "char_end, content, content_sha256) VALUES ($1, $2, $3, $4, 0, $5, $6, $7)",
            chunk_id(uuid.UUID(document_id), len(stored)), org.tenant_id, uuid.UUID(document_id),
            len(stored), len(text), text, hashlib.sha256(text.encode()).hexdigest(),
        )  # fmt: skip
    result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result == {"status": "failed", "error_code": "chunk_integrity_failed"}
    assert len(points(qdrant, org.tenant_id, document_id)) == 1  # nothing written


async def test_altered_chunk_text_is_detected(
    org: Org, qdrant: QdrantServer, worker_app: Celery,  # noqa: F811
    migrated_postgres: PostgresInfo,
) -> None:  # fmt: skip
    document_id = ready_document(org)
    stored = await chunks(migrated_postgres, org.tenant_id, document_id)
    # Simulates storage-level corruption: the append-only trigger is bypassed on purpose.
    async with superuser(migrated_postgres) as conn, conn.transaction():
        await conn.execute("SET LOCAL session_replication_role = replica")
        await conn.execute(
            "UPDATE document_chunks SET content = upper(content) WHERE id = $1", stored[0]["id"]
        )
    result = send(worker_app, REINDEX_TASK, org.tenant_id, document_id)
    assert result == {"status": "failed", "error_code": "chunk_integrity_failed"}


# ================================================================== authorization and bulk


def test_authorization(org: Org) -> None:
    document_id = ready_document(org)
    assert org.post(f"/v1/documents/{document_id}/reindex", "viewer").status_code == 403
    assert org.post("/v1/documents/reindex", "member", json={}).status_code == 403
    member_key = key_headers(org.api_key("member")["secret"])
    assert org.post(f"/v1/documents/{document_id}/reindex", member_key).status_code == 202
    developer_key = key_headers(org.api_key("developer")["secret"])
    assert org.post("/v1/documents/reindex", developer_key, json={}).status_code == 403
    assert org.client.post(f"/v1/documents/{document_id}/reindex").status_code == 401
    assert org.post("/v1/documents/reindex", "admin", json={"limit": 0}).status_code == 422
    assert org.post("/v1/documents/reindex", "admin", json={"tenant_id": "x"}).status_code == 422


def test_workspace_reindex_queues_only_incomplete_documents(
    org: Org, other: Org, qdrant: QdrantServer
) -> None:
    complete = ready_document(org, name="complete.md")
    broken = ready_document(org, name="broken.md")
    theirs = ready_document(other, name="theirs.md", who="owner")
    lose_points(qdrant, broken)
    lose_points(qdrant, theirs)
    resp = org.post("/v1/documents/reindex", "owner", json={})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert (body["considered"], body["queued"], body["already_complete"]) == (2, 1, 1)
    assert body["next_after"] is None
    wait_complete(org, broken)
    assert status(org, complete)["state"] == "complete"
    # The other workspace was not touched by this request.
    assert other.get(f"/v1/documents/{theirs}/index-status", "viewer").json()["state"] == "missing"


def test_workspace_reindex_pages_through_documents(org: Org) -> None:
    ids = sorted(ready_document(org, name=f"doc{i}.md") for i in range(3))
    first = org.post("/v1/documents/reindex", "admin",
                     json={"only_incomplete": False, "limit": 2}).json()  # fmt: skip
    assert (first["considered"], first["queued"]) == (2, 2)
    assert first["next_after"] == ids[1]
    second = org.post("/v1/documents/reindex", "admin",
                      json={"only_incomplete": False, "limit": 2,
                            "after": first["next_after"]}).json()  # fmt: skip
    assert (second["considered"], second["queued"], second["next_after"]) == (1, 1, None)
