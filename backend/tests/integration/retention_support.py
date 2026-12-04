"""Shared helpers for the Milestone 4.1 retention tests (disposable containers only).

Every destructive step runs against the session's testcontainers PostgreSQL. ``assert_disposable``
proves it before the first test: the server is a container labelled by testcontainers, reached on
a random host port, and it is not one of the pilot's containers.

Time is controlled by moving row timestamps back (superuser, ``session_replication_role =
replica`` so the guard triggers don't re-stamp them). The database clock is never faked and no
purge function accepts a caller-supplied time.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import redis

from nexus.core.config import Settings
from nexus.core.container import Container
from nexus.core.purge_db import PurgeDatabase, create_purge_database
from nexus.core.storage import S3ObjectStorage
from nexus.modules.retention.intents import Boundary
from nexus.modules.retention.purger import DocumentPurger, PurgeOutcome
from nexus.modules.retention.sweep import Publish, RetentionSweeper, SweepReport
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    qdrant_settings,
    s3_settings,
)
from tests.integration.gateway_support import app_connection, set_ctx, superuser

PROCESS = "test-retention@pytest:1"
PILOT_CONTAINERS = ("nexus-g219-postgres-1", "nexus-g215-postgres-1")


def assert_disposable(pg: PostgresInfo) -> str:
    """The database under test is a testcontainers container, never a pilot database."""
    rows = (
        subprocess.run(
            [  # noqa: S607 - the docker CLI from PATH, as everywhere in the test suite
                "docker",
                "ps",
                "--format",
                '{{.ID}}|{{.Names}}|{{.Label "org.testcontainers"}}|{{.Ports}}',
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        .stdout.strip()
        .splitlines()
    )
    out = [r for r in rows if f":{pg.port}->5432/tcp" in r.split("|")[3]]
    assert len(out) == 1, f"expected exactly one container publishing {pg.port}: {out}"
    container_id, name, label, _ = out[0].split("|")
    assert label == "true", f"{name} is not a testcontainers container"
    assert name not in PILOT_CONTAINERS, name
    assert pg.port != 5432, "the disposable database never uses the default port"
    return container_id


def purge_settings(pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, **extra: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": pg.app_url,
        "purge_database_url": pg.purge_url,
        "retention_ledger_bucket": s3.ledger_bucket,
        "retention_ledger_access_key_id": s3.ledger_access_key,
        "retention_ledger_secret_access_key": s3.ledger_secret_key,
        **qdrant_settings(qdrant, "admin"),
    }
    return s3_settings(s3, **{**values, **extra})


@dataclass
class Env:
    db: PurgeDatabase
    container: Container
    settings: Settings
    ledger: S3ObjectStorage  # the deletion ledger's own bucket and identity

    @property
    def storage(self) -> Any:
        return self.container.storage

    @property
    def vectors(self) -> Any:
        return self.container.vectors


@asynccontextmanager
async def purge_env(
    pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, *, url: str | None = None
) -> AsyncIterator[Env]:
    settings = purge_settings(pg, s3, qdrant)
    container = await Container.create(settings)
    db = create_purge_database(settings, url=url)
    ledger = S3ObjectStorage.ledger_from_settings(settings)
    await ledger.open()
    try:
        yield Env(db, container, settings, ledger)
    finally:
        await ledger.close()
        await db.dispose()
        await container.aclose()


def purge(
    pg: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
    tenant: uuid.UUID,
    document: str,
    *,
    storage: Callable[[Any], Any] | None = None,
    vectors: Callable[[Any], Any] | None = None,
    ledger: Callable[[Any], Any] | None = None,
    boundary: Boundary | None = None,
) -> PurgeOutcome:
    async def go() -> PurgeOutcome:
        async with purge_env(pg, s3, qdrant) as env:
            st = storage(env.storage) if storage else env.storage
            ve = vectors(env.vectors) if vectors else env.vectors
            le = ledger(env.ledger) if ledger else env.ledger
            purger = DocumentPurger(env.db, st, ve, ledger=le, process=PROCESS, boundary=boundary)
            return await purger.purge(tenant, uuid.UUID(document))

    return asyncio.run(go())


def sweep(
    pg: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
    *,
    publish: Publish | None = None,
    tenant: uuid.UUID | None = None,
    url: str | None = None,
    ledger: Callable[[Any], Any] | None = None,
    boundary: Boundary | None = None,
) -> SweepReport:
    async def go() -> SweepReport:
        async with purge_env(pg, s3, qdrant, url=url) as env:
            le = ledger(env.ledger) if ledger else env.ledger
            purger = DocumentPurger(env.db, env.storage, env.vectors, ledger=le, process=PROCESS)
            sweeper = RetentionSweeper(
                env.db,
                ledger=le,
                boundary=boundary,
                process=PROCESS,
                batch_size=50,
                csrf_secret=env.settings.csrf_secret.get_secret_value(),
                publish=publish,
                purger=None if publish else purger,
            )
            return await sweeper.sweep(tenant=tenant)

    return asyncio.run(go())


def sql(pg: PostgresInfo, query: str, *args: Any, replica: bool = False) -> list[dict[str, Any]]:
    """Superuser query (RLS bypassed). ``replica``: guard triggers off, to move timestamps."""

    async def go() -> list[dict[str, Any]]:
        async with superuser(pg) as conn, conn.transaction():
            if replica:
                await conn.execute("SET LOCAL session_replication_role = replica")
            return [dict(r) for r in await conn.fetch(query, *args)]

    return asyncio.run(go())


def age_deletion(pg: PostgresInfo, document: str, *, days: int = 7, seconds: float = 1.0) -> None:
    """Move a deleted document back in time: deleted ``days`` days and ``seconds`` seconds ago,
    with the schedule's eligibility kept at exactly deleted_at + grace (as the trigger set it).
    Negative ``seconds`` leaves it that many seconds short of the grace period."""
    sql(
        pg,
        "UPDATE documents SET deleted_at = clock_timestamp() - make_interval(days => $2) "
        "- make_interval(secs => $3) WHERE id = $1",
        uuid.UUID(document),
        days,
        seconds,
        replica=True,
    )
    sql(
        pg,
        "UPDATE retention_document_purges AS s SET deleted_at = d.deleted_at, "
        "eligible_at = d.deleted_at + make_interval(days => s.grace_days), next_attempt_at = NULL "
        "FROM documents AS d WHERE d.id = s.document_id AND s.document_id = $1",
        uuid.UUID(document),
        replica=True,
    )


def soft_delete_in_db(pg: PostgresInfo, tenant: uuid.UUID, user: uuid.UUID, document: str) -> None:
    """Delete exactly as the API's transaction does, but publish no deindex task (as if that
    message was lost): the document's vectors are still in Qdrant when the purge runs."""

    async def go() -> None:
        async with app_connection(pg) as conn, conn.transaction():
            await set_ctx(conn, tenant, user)
            await conn.execute(
                "UPDATE documents SET deleted_at = now(), deleted_by_type = 'user', "
                "deleted_by_user_id = $2 WHERE id = $1",
                uuid.UUID(document),
                user,
            )

    asyncio.run(go())


def physical(
    pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, tenant: uuid.UUID, document: str
) -> dict[str, Any]:
    """Where the document still exists: PostgreSQL rows, the object, Qdrant points."""
    doc = uuid.UUID(document)
    counts = sql(
        pg,
        "SELECT (SELECT count(*) FROM document_chunks WHERE document_id = $1) AS chunks, "
        "(SELECT count(*) FROM document_ingestions WHERE document_id = $1) AS ingestions, "
        "(SELECT count(*) FROM document_ingestion_progress WHERE document_id = $1) AS progress, "
        "(SELECT count(*) FROM document_trust WHERE document_id = $1) AS trust, "
        "(SELECT count(*) FROM document_screening_history WHERE document_id = $1) AS history, "
        "(SELECT count(*) FROM document_judge_verdicts WHERE document_id = $1) AS verdicts",
        doc,
    )[0]
    row = sql(
        pg,
        "SELECT filename, content_sha256, storage_key, deleted_at, purged_at "
        "FROM documents WHERE id = $1",
        doc,
    )[0]

    async def stores() -> tuple[bool, int]:
        async with purge_env(pg, s3, qdrant) as env:
            head = await env.storage.head(row["storage_key"])
            points = await env.vectors.count_document_everywhere(tenant, doc)
            return head is not None, points

    has_object, points = asyncio.run(stores())
    return {**counts, **row, "object": has_object, "points": points}


def redis_contains(url: str, needle: bytes) -> list[str]:
    """Every Redis key (all 16 databases) whose name or value contains ``needle``."""
    found: list[str] = []
    for db in range(16):
        client: Any = redis.Redis.from_url(f"{url}/{db}")  # synchronous client
        try:
            for key in client.scan_iter(count=500):
                kind = client.type(key)
                if kind == b"string":
                    values = [client.get(key) or b""]
                elif kind == b"hash":
                    values = [b"".join(k + v for k, v in client.hgetall(key).items())]
                elif kind == b"list":
                    values = client.lrange(key, 0, -1)
                elif kind == b"set":
                    values = list(client.smembers(key))
                elif kind == b"zset":
                    values = client.zrange(key, 0, -1)
                else:
                    values = []
                if needle in key or any(needle in v for v in values):
                    found.append(f"{db}:{key!r}")
        finally:
            client.close()
    return found


def purge_log(pg: PostgresInfo, tenant: uuid.UUID | None, data_class: str) -> list[dict[str, Any]]:
    rows = sql(
        pg,
        "SELECT record_id, reason, policy_days, process, details FROM retention_purge_log "
        "WHERE tenant_id IS NOT DISTINCT FROM $1 AND data_class = $2 ORDER BY purged_at",
        tenant,
        data_class,
    )
    for row in rows:
        row["details"] = (
            json.loads(row["details"]) if isinstance(row["details"], str) else row["details"]
        )
    return rows
