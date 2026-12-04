# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Milestone 4.1: the purge role, document purging, legal holds and failure recovery.

Real PostgreSQL (disposable testcontainer: ``assert_disposable``), SeaweedFS, Qdrant, Redis,
RabbitMQ and the in-process workers. Purges run on the real ``nexus_purge`` role.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy.exc import DBAPIError

from nexus.core.purge_db import PurgeRoleError, create_purge_database, purge_context
from nexus.core.storage import StorageError
from nexus.modules.retention import repository as repo
from nexus.modules.retention.intents import IntentLedger
from nexus.modules.retention.purger import DocumentPurger
from tests.integration.conftest import PostgresInfo, QdrantServer, S3Info
from tests.integration.gateway_support import app_connection, owner_connection, set_ctx
from tests.integration.mgmt_support import Org, new_org
from tests.integration.retention_support import (
    PROCESS,
    age_deletion,
    assert_disposable,
    physical,
    purge,
    purge_env,
    purge_log,
    redis_contains,
    soft_delete_in_db,
    sql,
    sweep,
)
from tests.integration.test_documents_ingestion import (  # noqa: F401 - shared fixture
    upload,
    worker_app,
)
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    PLAN,
    _release_result_subscriptions,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)

BACKEND = Path(__file__).resolve().parents[2]
DEFINERS_SQL = (
    "SELECT p.proname FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner "
    "WHERE p.pronamespace = 'public'::regnamespace AND r.rolname = 'nexus_retention'"
)


@pytest.fixture(scope="module", autouse=True)
def _disposable(migrated_postgres: PostgresInfo) -> None:
    assert_disposable(migrated_postgres)


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "member", "viewer"))


def _marker() -> str:
    return f"RETAINMARK{uuid.uuid4().hex}"


def _deleted(org: Org, content: str | None = None, *, via_api: bool = True) -> str:
    doc = ready(org, content or f"## Note\n\n{_marker()} closes the depot on Fridays.\n")
    if via_api:
        assert org.delete(f"/v1/documents/{doc}", "member").status_code == 204
    return doc


# ================================================================== roles and privileges


async def test_purge_role_has_no_table_privileges_only_the_purge_functions(
    migrated_postgres: PostgresInfo,
) -> None:
    pg = migrated_postgres
    async with app_connection(pg):
        pass  # connects: the runtime role is unchanged
    conn = await asyncpg.connect(pg.dsn("nexus_purge", pg.purge_password))
    try:
        assert await conn.fetchval("SELECT current_user") == "nexus_purge"
        grants = await conn.fetch(
            "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee = 'nexus_purge'"
        )
        columns = await conn.fetch(
            "SELECT table_name FROM information_schema.column_privileges "
            "WHERE grantee = 'nexus_purge'"
        )
        assert grants == []
        assert columns == []
        callable_ = {
            r["proname"]
            for r in await conn.fetch(
                "SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace "
                "AND has_function_privilege('nexus_purge', p.oid, 'EXECUTE') "
                "AND NOT has_function_privilege('public', p.oid, 'EXECUTE')"
            )
        }
        assert callable_
        assert all(name.startswith("nexus_retention_") for name in callable_)
        assert "nexus_retention_schedule_document" not in callable_  # the trigger function
        # Direct access to retained data is refused: no table privilege at all.
        for statement in (
            "SELECT 1 FROM document_chunks LIMIT 1",
            "DELETE FROM document_chunks",
            "DELETE FROM audit_log",
            "SELECT 1 FROM legal_holds",
            "INSERT INTO legal_holds (id) VALUES (gen_random_uuid())",
            "SET ROLE nexus_retention",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(statement)
        # Without a workspace context the functions refuse (they never guess a tenant).
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetchval(
                "SELECT nexus_retention_purge_conversations(gen_random_uuid(), 10, 'x')"
            )
    finally:
        await conn.close()


async def test_runtime_roles_gain_nothing(migrated_postgres: PostgresInfo) -> None:
    pg = migrated_postgres
    async with app_connection(pg) as conn:
        roles = await conn.fetchrow(
            "SELECT rolcanlogin, rolsuper, rolbypassrls, rolinherit FROM pg_roles "
            "WHERE rolname = 'nexus_retention'"
        )
        assert tuple(roles) == (False, False, False, False)
        deletes = await conn.fetch(
            "SELECT table_name FROM information_schema.role_table_grants "
            "WHERE grantee IN ('nexus_app', 'nexus_recon', 'nexus_purge') "
            "AND privilege_type = 'DELETE'"
        )
        assert deletes == []
        definers = {r["proname"] for r in await conn.fetch(DEFINERS_SQL)}
        assert len(definers) >= 20
        for name in definers:
            assert not await conn.fetchval(
                "SELECT bool_or(has_function_privilege('nexus_app', p.oid, 'EXECUTE')) "
                "FROM pg_proc p WHERE p.proname = $1",
                name,
            ), name
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetchval("SELECT nexus_retention_tenants()")
        for table in ("legal_holds", "retention_document_purges", "retention_purge_log"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetch(f"SELECT 1 FROM {table} LIMIT 1")
        # The append-only guards still refuse the runtime role (and every role but retention).
        async with conn.transaction():
            await set_ctx(conn, uuid.uuid4())
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("DELETE FROM document_chunks")


async def test_the_gateway_refuses_any_role_but_the_purge_role(
    migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    from tests.integration.retention_support import purge_settings

    settings = purge_settings(migrated_postgres, s3, qdrant)
    for url in (migrated_postgres.app_url, migrated_postgres.owner_url):
        db = create_purge_database(settings, url=url)
        try:
            with pytest.raises(PurgeRoleError):
                await db.verify()
        finally:
            await db.dispose()


# ================================================================== the 7-day lifecycle


def test_a_deleted_document_is_scheduled_for_exactly_seven_days_later(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    doc = _deleted(org)
    (row,) = sql(
        migrated_postgres,
        "SELECT d.deleted_at, s.eligible_at, s.grace_days, s.completed_at "
        "FROM documents d JOIN retention_document_purges s ON s.document_id = d.id "
        "WHERE d.id = $1",
        uuid.UUID(doc),
    )
    assert row["grace_days"] == 7
    assert row["completed_at"] is None
    assert row["eligible_at"] - row["deleted_at"] == timedelta(days=7)
    # Inaccessible at once: not listed, not readable, not retrievable.
    assert org.get(f"/v1/documents/{doc}", "member").status_code == 404
    listed = org.get("/v1/documents", "member").json()["items"]
    assert doc not in {d["id"] for d in listed}
    hits = org.post(
        "/v1/rag/query",
        "member",
        json={"question": "When does the depot close?", "mode": "retrieve"},
    ).json()
    assert doc not in {c["document_id"] for c in hits["citations"]}
    # Deleting again changes nothing (one deletion, one schedule).
    assert org.delete(f"/v1/documents/{doc}", "member").status_code == 404
    assert (
        len(
            sql(
                migrated_postgres,
                "SELECT 1 FROM retention_document_purges WHERE document_id = $1",
                uuid.UUID(doc),
            )
        )
        == 1
    )


def test_no_purge_before_the_grace_period_ends(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    doc = _deleted(org)
    age_deletion(migrated_postgres, doc, days=7, seconds=-30)  # 30 s short of 7 days
    assert purge(migrated_postgres, s3, qdrant, org.tenant_id, doc).status == "not_due"
    report = sweep(migrated_postgres, s3, qdrant, tenant=org.tenant_id)
    assert report.documents == {}
    state = physical(migrated_postgres, s3, qdrant, org.tenant_id, doc)
    assert state["chunks"] > 0
    assert state["object"]
    assert state["purged_at"] is None


def test_after_seven_days_every_copy_is_purged_and_recorded(
    org: Org,
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
    redis_url: str,
    fake: Any,
) -> None:
    pg = migrated_postgres
    marker = _marker()
    content = f"## Depot\n\nThe {marker} depot closes on Fridays from April onwards.\n"
    doc = ready(org, content)
    # Cite it in a saved conversation first (the citation must survive the purge as a record).
    conversation = org.post("/v1/conversations", "member", json={}).json()["id"]
    from tests.integration.test_rag_api import answer

    fake._script = [answer("The depot closes on Fridays [S1].")]
    turn = org.post(
        f"/v1/conversations/{conversation}/messages",
        "member",
        json={"question": "When does the depot close?"},
    )
    assert turn.status_code == 200, turn.text
    # Delete without the deindex message (as if it was lost): vectors are still in Qdrant.
    soft_delete_in_db(pg, org.tenant_id, org["member"].user_id, doc)
    before = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert before["chunks"] > 0
    assert before["object"]
    assert before["points"] > 0
    age_deletion(pg, doc, days=7, seconds=1)

    outcome = purge(pg, s3, qdrant, org.tenant_id, doc)
    assert outcome.status == "purged", outcome
    after = physical(pg, s3, qdrant, org.tenant_id, doc)
    for gone in ("chunks", "ingestions", "progress", "trust", "history", "verdicts", "points"):
        assert after[gone] == 0, (gone, after)
    assert after["object"] is False
    assert after["filename"] == "purged"
    assert after["content_sha256"] == "0" * 64
    assert after["purged_at"] is not None
    assert after["deleted_at"] is not None  # the tombstone keeps the deletion record
    # No cache holds the text: nothing in any Redis database contains the marker.
    assert redis_contains(redis_url, marker.encode()) == []
    # Recorded: the purge log (ids and counts only) and the workspace's audit log.
    (logged,) = purge_log(pg, org.tenant_id, "document")
    assert logged["record_id"] == uuid.UUID(doc)
    assert logged["reason"] == "document_deleted"
    assert logged["policy_days"] == 7
    assert logged["process"] == PROCESS
    assert logged["details"]["chunks"] == before["chunks"]
    assert marker not in str(logged)
    audit = org.get("/v1/audit-log", "owner", params={"action": "retention.document_purged"})
    assert [e["resource_id"] for e in audit.json()["items"]] == [doc]
    # The stored citation keeps its record but says "purged" and shows no file name.
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    (reply_message,) = [m for m in detail["messages"] if m["role"] == "assistant"]
    (cited,) = [c for c in reply_message["citations"] if c["document_id"] == doc]
    assert cited["availability"] == "purged"
    assert cited["filename"] == "Permanently deleted document"
    # A second purge finds it completed; nothing is logged twice.
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "completed"
    assert len(purge_log(pg, org.tenant_id, "document")) == 1
    # An ingestion racing the purge can't bring its chunks back.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        asyncio.run(_insert_chunk(pg, org.tenant_id, doc))


async def _insert_chunk(pg: PostgresInfo, tenant: uuid.UUID, doc: str) -> None:
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, tenant)
        await conn.execute(
            "INSERT INTO document_chunks (id, tenant_id, document_id, chunk_index, char_start, "
            "char_end, content, content_sha256) VALUES ($1, $2, $3, 0, 0, 5, 'hello', $4)",
            uuid.uuid4(),
            tenant,
            uuid.UUID(doc),
            "a" * 64,
        )


# ================================================================== legal holds


def _hold(pg: PostgresInfo, tenant: uuid.UUID, scope: str, **target: uuid.UUID) -> uuid.UUID:
    async def go() -> uuid.UUID:
        from nexus.core.migration_db import migration_connection
        from nexus.modules.retention import holds

        async with migration_connection(url=pg.owner_url) as conn:
            return await holds.place(
                conn,
                tenant_id=tenant,
                scope=scope,
                reason="Litigation hold LH-1",
                operator="ops.test",
                document_id=target.get("document"),
                user_id=target.get("user"),
            )

    return asyncio.run(go())


def _release(pg: PostgresInfo, hold: uuid.UUID) -> bool:
    async def go() -> bool:
        from nexus.core.migration_db import migration_connection
        from nexus.modules.retention import holds

        async with migration_connection(url=pg.owner_url) as conn:
            return await holds.release(conn, hold, reason="Matter closed", operator="ops.test")

    return asyncio.run(go())


@pytest.mark.parametrize("scope", ["document", "tenant", "user"])
def test_a_legal_hold_prevents_the_purge_until_released(
    scope: str, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _deleted(org)
    age_deletion(pg, doc)
    target = {
        "document": {"document": uuid.UUID(doc)},
        "tenant": {},
        "user": {"user": org["member"].user_id},
    }[scope]
    hold = _hold(pg, org.tenant_id, scope, **target)
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "held"
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.documents == {}  # a held document is not even due
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert state["chunks"] > 0
    assert state["object"]
    assert state["purged_at"] is None
    # Workspace owners can neither see nor lift it (no API, no privilege for the runtime role).
    assert org.get("/v1/retention", "owner").json()["platform"]["legal_holds_override_retention"]
    # A released hold is final, and purging resumes.
    assert _release(pg, hold) is True
    assert _release(pg, hold) is False
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "purged"


def test_a_hold_placed_during_a_purge_waits_for_it_and_then_stops_the_next(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """Atomicity: the purge holds the workspace's retention lock (shared) from its hold check to
    its commit; creating a hold needs it exclusively."""
    pg = migrated_postgres
    first, second = _deleted(org), _deleted(org)
    age_deletion(pg, first)
    age_deletion(pg, second)

    async def go() -> None:
        async with purge_env(pg, s3, qdrant) as env:
            await env.db.verify()
            async with env.db.scoped(purge_context(org.tenant_id)) as session:
                claim = await repo.claim_document(session, uuid.UUID(first))
                assert claim.claimed
                async with owner_connection(pg) as owner:
                    await owner.execute("SET lock_timeout = '1s'")
                    with pytest.raises(asyncpg.LockNotAvailableError):
                        await owner.execute(
                            "INSERT INTO legal_holds (id, tenant_id, scope, reason, created_by) "
                            "VALUES (gen_random_uuid(), $1, 'tenant', 'Matter X', 'ops')",
                            org.tenant_id,
                        )
                # The purge's write-ahead intent (ledger durability): without it the database
                # refuses every step below (NXR05).
                assert await IntentLedger(env.ledger).open(session, "document", uuid.UUID(first))
                await env.vectors.delete_document(org.tenant_id, uuid.UUID(first))
                await repo.record_step(session, uuid.UUID(first), "vectors")
                await env.storage.delete(claim.storage_key)
                await repo.record_step(session, uuid.UUID(first), "object")
                await repo.finish_document(session, uuid.UUID(first), PROCESS, {})

    asyncio.run(go())
    _hold(pg, org.tenant_id, "tenant")  # now it goes through at once
    assert purge(pg, s3, qdrant, org.tenant_id, second).status == "held"
    assert physical(pg, s3, qdrant, org.tenant_id, first)["purged_at"] is not None


# ================================================================== failures and recovery


class _BlockingStorage:
    """Object storage whose delete waits for a signal (the purge is mid-flight meanwhile)."""

    def __init__(self, inner: Any, entered: asyncio.Event, release: asyncio.Event) -> None:
        self.inner, self.entered, self.release = inner, entered, release

    async def delete(self, key: str) -> None:
        self.entered.set()
        await self.release.wait()
        await self.inner.delete(key)

    async def head(self, key: str) -> Any:
        return await self.inner.head(key)


def test_a_duplicate_delivery_is_busy_and_the_purge_happens_once(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _deleted(org)
    age_deletion(pg, doc)

    async def go() -> tuple[str, str]:
        async with purge_env(pg, s3, qdrant) as one, purge_env(pg, s3, qdrant) as two:
            entered, release = asyncio.Event(), asyncio.Event()
            first = DocumentPurger(
                one.db,
                _BlockingStorage(one.storage, entered, release),
                one.vectors,
                ledger=one.ledger,
                process=PROCESS,
            )
            duplicate = DocumentPurger(
                two.db, two.storage, two.vectors, ledger=two.ledger, process=PROCESS
            )
            task = asyncio.create_task(first.purge(org.tenant_id, uuid.UUID(doc)))
            await asyncio.wait_for(entered.wait(), 30)
            busy = await duplicate.purge(org.tenant_id, uuid.UUID(doc))
            release.set()
            done = await task
            return busy.status, done.status

    assert asyncio.run(go()) == ("busy", "purged")
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "completed"
    assert (
        len(
            [
                r
                for r in purge_log(pg, org.tenant_id, "document")
                if r["record_id"] == uuid.UUID(doc)
            ]
        )
        == 1
    )


class _FailingStorage:
    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def delete(self, key: str) -> None:
        raise StorageError("delete failed (injected)")

    async def head(self, key: str) -> Any:
        return await self.inner.head(key)


class _FailingVectors:
    async def delete_document(self, *_: Any) -> None:
        raise ConnectionError("qdrant down (injected)")

    async def count_document_everywhere(self, *_: Any) -> int:
        return 1


def test_a_partial_storage_failure_is_retried_and_never_recorded_as_complete(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _deleted(org)
    age_deletion(pg, doc)
    uid = uuid.UUID(doc)
    # Object storage fails after the vectors were removed: progress is kept, completion is not.
    failed = purge(pg, s3, qdrant, org.tenant_id, doc, storage=_FailingStorage)
    assert (failed.status, failed.error_code) == ("failed", "object_delete_failed")
    (row,) = sql(pg, "SELECT * FROM retention_document_purges WHERE document_id = $1", uid)
    assert row["vectors_purged_at"] is not None
    assert row["object_purged_at"] is None
    assert row["completed_at"] is None
    assert row["attempts"] == 1
    assert row["last_error"] == "object_delete_failed"
    assert row["next_attempt_at"] is not None
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert state["chunks"] > 0
    assert state["object"]
    assert state["purged_at"] is None
    # The database itself refuses to finish while a storage step is missing.
    with pytest.raises(DBAPIError, match="external purge steps are incomplete"):
        asyncio.run(_finish_directly(pg, s3, qdrant, org.tenant_id, uid))
    # ... and the CHECK constraint backs that up for any writer.
    with pytest.raises(asyncpg.CheckViolationError):
        sql(
            pg,
            "UPDATE retention_document_purges SET completed_at = now() WHERE document_id = $1",
            uid,
            replica=True,
        )
    # Backing off: not due again until next_attempt_at.
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).documents == {}
    # Qdrant failing records nothing at all.
    sql(
        pg,
        "UPDATE retention_document_purges SET next_attempt_at = NULL WHERE document_id = $1",
        uid,
        replica=True,
    )
    # (the vector step is already done; a fresh document shows the vector failure)
    other_doc = _deleted(org)
    age_deletion(pg, other_doc)
    vector_fail = purge(
        pg, s3, qdrant, org.tenant_id, other_doc, vectors=lambda _: _FailingVectors()
    )
    assert vector_fail.error_code == "vector_delete_failed"
    (row2,) = sql(
        pg, "SELECT * FROM retention_document_purges WHERE document_id = $1", uuid.UUID(other_doc)
    )
    assert row2["vectors_purged_at"] is None
    assert row2["object_purged_at"] is None
    # The retry (by the sweep, once due) completes: only the missing step is repeated.
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.documents == {"purged": 1}
    (row,) = sql(pg, "SELECT * FROM retention_document_purges WHERE document_id = $1", uid)
    assert row["completed_at"] is not None
    assert row["attempts"] == 1
    assert row["last_error"] is None
    assert physical(pg, s3, qdrant, org.tenant_id, doc)["object"] is False


async def _finish_directly(
    pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, tenant: uuid.UUID, doc: uuid.UUID
) -> None:
    async with purge_env(pg, s3, qdrant) as env, env.db.scoped(purge_context(tenant)) as session:
        await repo.finish_document(session, doc, PROCESS, {})


def test_a_lost_purge_message_is_published_again_by_the_next_sweep(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _deleted(org)
    age_deletion(pg, doc)
    lost: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def drop(tenant: uuid.UUID, document: uuid.UUID) -> None:
        lost.append((tenant, document))  # published, then lost by the broker

    first = sweep(pg, s3, qdrant, publish=drop, tenant=org.tenant_id)
    assert first.documents_published == 1
    assert lost == [(org.tenant_id, uuid.UUID(doc))]
    again = sweep(pg, s3, qdrant, publish=drop, tenant=org.tenant_id)
    assert again.documents_published == 1  # still due: published again
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).documents == {"purged": 1}
    # A deleted document without any schedule (deleted before 0028) is reconciled, with a full
    # grace period from now.
    orphan = _deleted(org)
    sql(
        pg,
        "DELETE FROM retention_document_purges WHERE document_id = $1",
        uuid.UUID(orphan),
        replica=True,
    )
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.scheduled == 1
    (row,) = sql(
        pg,
        "SELECT eligible_at - clock_timestamp() AS remaining FROM "
        "retention_document_purges WHERE document_id = $1",
        uuid.UUID(orphan),
    )
    assert row["remaining"].days == 6  # 7 days minus the seconds since


_CHILD = r"""
import asyncio, json, sys, uuid
sys.path.insert(0, sys.argv[2])
from tests.conftest import build_settings
from nexus.core.container import Container
from nexus.core.purge_db import create_purge_database
from nexus.core.storage import S3ObjectStorage
from nexus.modules.retention.purger import DocumentPurger

cfg = json.loads(sys.argv[1])

class Hang:
    def __init__(self, inner): self.inner = inner
    async def delete(self, key):
        print("PURGING", flush=True)   # the vectors are gone, the transaction is open
        await asyncio.sleep(3600)
    async def head(self, key): return await self.inner.head(key)

async def main():
    settings = build_settings(**cfg["settings"])
    container = await Container.create(settings)
    db = create_purge_database(settings)
    ledger = S3ObjectStorage.ledger_from_settings(settings)
    await ledger.open()
    purger = DocumentPurger(db, Hang(container.storage), container.vectors, ledger=ledger,
                            process="child:1")
    await purger.purge(uuid.UUID(cfg["tenant"]), uuid.UUID(cfg["document"]))

asyncio.run(main())
"""


def test_a_killed_purge_leaves_nothing_half_done_and_is_retried(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """The purging process is killed (SIGKILL on Linux; TerminateProcess, its Windows equivalent,
    here: no handler runs, no cleanup) with its transaction open, right after Qdrant deleted the
    points. PostgreSQL rolls the transaction back: the claim, the recorded step and the locks
    vanish, and the next attempt redoes the (idempotent) steps and completes."""
    from tests.integration.retention_support import purge_settings

    pg = migrated_postgres
    doc = _deleted(org)
    age_deletion(pg, doc)
    settings = purge_settings(pg, s3, qdrant)
    values = {
        "database_url": pg.app_url,
        "purge_database_url": pg.purge_url,
        "s3_endpoint_url": settings.s3_endpoint_url,
        "s3_bucket": settings.s3_bucket,
        "s3_access_key_id": settings.s3_access_key_id.get_secret_value()
        if settings.s3_access_key_id
        else None,
        "s3_secret_access_key": settings.s3_secret_access_key.get_secret_value()
        if settings.s3_secret_access_key
        else None,
        "qdrant_url": settings.qdrant_url,
        "qdrant_access": "admin",
        "qdrant_api_key": settings.qdrant_api_key.get_secret_value()
        if settings.qdrant_api_key
        else None,
        "retention_ledger_bucket": s3.ledger_bucket,
        "retention_ledger_access_key_id": s3.ledger_access_key,
        "retention_ledger_secret_access_key": s3.ledger_secret_key,
    }
    import json

    cfg = json.dumps({"settings": values, "tenant": str(org.tenant_id), "document": doc})
    child = subprocess.Popen(  # noqa: S603 - fixed argv
        [sys.executable, "-c", _CHILD, cfg, str(BACKEND)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
    )
    try:
        line = child.stdout.readline() if child.stdout else ""
        assert line.strip() == "PURGING", (line, child.stderr.read() if child.stderr else "")
        # Mid-purge: the schedule row is locked by the child.
        assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "busy"
        assert physical(pg, s3, qdrant, org.tenant_id, doc)["points"] == 0  # Qdrant already done
        child.kill()
        child.wait(30)
    finally:
        if child.poll() is None:
            child.kill()
    deadline = time.monotonic() + 30
    while (
        sql(
            pg,
            "SELECT 1 FROM pg_stat_activity WHERE application_name = 'nexus-retention' "
            "AND state LIKE 'idle in transaction%'",
        )
        and time.monotonic() < deadline
    ):
        time.sleep(0.5)  # the server notices the dead connection and rolls back
    (row,) = sql(
        pg, "SELECT * FROM retention_document_purges WHERE document_id = $1", uuid.UUID(doc)
    )
    assert row["vectors_purged_at"] is None
    assert row["completed_at"] is None
    assert row["attempts"] == 0
    outcome = purge(pg, s3, qdrant, org.tenant_id, doc)
    assert outcome.status == "purged", outcome
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (state["chunks"], state["object"], state["points"]) == (0, False, 0)


def test_retrieval_keeps_working_while_a_document_is_purged(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    live = ready(org, PLAN, name="plan.md")
    docs = [_deleted(org) for _ in range(3)]
    for doc in docs:
        age_deletion(pg, doc)
    stop = threading.Event()
    seen: list[tuple[int, set[str]]] = []

    def query() -> None:
        while not stop.is_set():
            resp = org.post(
                "/v1/rag/query",
                "member",
                json={"question": "When does the launch move?", "mode": "retrieve"},
            )
            found = {c["document_id"] for c in resp.json()["citations"]}
            seen.append((resp.status_code, found))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(query) for _ in range(2)]
        try:
            report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
        finally:
            stop.set()  # never leave the query threads running (the pool would wait forever)
        for future in futures:
            future.result(60)
    assert report.documents == {"purged": 3}
    assert seen
    assert all(status == 200 for status, _ in seen), seen[:3]
    assert all(not (found & set(docs)) for _, found in seen)
    assert any(live in found for _, found in seen)


# ================================================================== the Celery path


@pytest.fixture
def retention_worker(
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
    rabbitmq_url: str,
    redis_url: str,
    tmp_path: Path,
) -> Any:
    """The retention-worker exactly as deployed: its own OS process (`nexus worker
    --queues=retention`) with the purge role's credentials. The shared in-process test worker
    consumes every other queue, never this one."""
    from tests.conftest import TEST_CSRF_SECRET, TEST_JWT_KEYPAIR

    pg = migrated_postgres
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("NEXUS_")},
        "NEXUS_ENV": "ci",
        "NEXUS_LOG_FORMAT": "console",
        "NEXUS_DATABASE_URL": pg.app_url,
        "NEXUS_PURGE_DATABASE_URL": pg.purge_url,
        "NEXUS_REDIS_URL": f"{redis_url}/3",
        "NEXUS_CELERY_BROKER_URL": rabbitmq_url,
        "NEXUS_CELERY_RESULT_BACKEND": f"{redis_url}/1",
        "NEXUS_S3_ENDPOINT_URL": s3.endpoint_url,
        "NEXUS_S3_BUCKET": s3.bucket,
        "NEXUS_S3_ACCESS_KEY_ID": s3.app_access_key,
        "NEXUS_S3_SECRET_ACCESS_KEY": s3.app_secret_key,
        "NEXUS_QDRANT_URL": qdrant.url,
        "NEXUS_QDRANT_API_KEY": qdrant.admin_key,
        "NEXUS_QDRANT_ACCESS": "admin",
        "NEXUS_CSRF_SECRET": TEST_CSRF_SECRET,
        "NEXUS_JWT_SIGNING_KEY": TEST_JWT_KEYPAIR.private_key_b64,
        "NEXUS_JWT_KEY_ID": TEST_JWT_KEYPAIR.kid,
        "NEXUS_RETENTION_SWEEP_INTERVAL_SECONDS": "0",
        # The deletion ledger's own bucket and identity (closure B).
        "NEXUS_RETENTION_LEDGER_BUCKET": s3.ledger_bucket,
        "NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID": s3.ledger_access_key,
        "NEXUS_RETENTION_LEDGER_SECRET_ACCESS_KEY": s3.ledger_secret_key,
    }
    log = (tmp_path / "retention-worker.log").open("w", encoding="utf-8")
    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "nexus",
            "worker",
            "--queues=retention",
            "--pool=solo",
            "--concurrency=1",
            "-n",
            "retention@%h",
            "--without-mingle",
            "--without-gossip",
        ],
        cwd=tmp_path,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        yield worker
    finally:
        worker.terminate()
        worker.wait(30)
        log.close()


def test_the_sweep_and_the_purges_run_as_tasks_on_the_retention_worker(
    org: Org,
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
    worker_app: Any,
    retention_worker: Any,
) -> None:
    pg = migrated_postgres
    doc = _deleted(org)
    age_deletion(pg, doc)
    # Published like beat does (the routing sends it to the retention queue only).
    assert worker_app.conf.task_routes["nexus.retention.*"] == {"queue": "retention"}
    result = worker_app.send_task("nexus.retention.sweep").get(timeout=180)
    assert result["documents_published"] >= 1
    assert "ledger" in result
    deadline = time.monotonic() + 120
    while physical(pg, s3, qdrant, org.tenant_id, doc)["purged_at"] is None:
        assert time.monotonic() < deadline, "the published purge task never ran"
        time.sleep(1)
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (state["chunks"], state["object"], state["points"]) == (0, False, 0)
    (logged,) = [
        r for r in purge_log(pg, org.tenant_id, "document") if r["record_id"] == uuid.UUID(doc)
    ]
    assert logged["process"].startswith("retention-worker@")
    # A sweep published twice is harmless: nothing is purged or logged twice.
    again = worker_app.send_task("nexus.retention.sweep").get(timeout=180)
    assert again["errors"] == []
    assert (
        len(
            [
                r
                for r in purge_log(pg, org.tenant_id, "document")
                if r["record_id"] == uuid.UUID(doc)
            ]
        )
        == 1
    )


# ================================================================== tenant isolation


def test_purges_holds_and_settings_never_cross_workspaces(
    org: Org, other: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    mine, theirs = _deleted(org), _deleted(other)
    age_deletion(pg, mine)
    age_deletion(pg, theirs)
    # The other workspace's document is invisible to a purge in this workspace's context.
    assert purge(pg, s3, qdrant, org.tenant_id, theirs).status == "not_scheduled"
    with pytest.raises(DBAPIError, match="not scheduled"):
        asyncio.run(_finish_directly(pg, s3, qdrant, org.tenant_id, uuid.UUID(theirs)))
    # A hold in one workspace holds nothing in the other.
    _hold(pg, org.tenant_id, "tenant")
    report = sweep(pg, s3, qdrant)
    assert physical(pg, s3, qdrant, org.tenant_id, mine)["purged_at"] is None
    assert physical(pg, s3, qdrant, other.tenant_id, theirs)["purged_at"] is not None
    assert report.errors == []
    # Settings are per workspace.
    resp = org.client.put("/v1/retention", headers=org._h("owner"), json={"conversation_days": 30})
    assert resp.status_code == 200, resp.text
    assert other.get("/v1/retention", "owner").json()["effective"]["conversation_days"] == 90
