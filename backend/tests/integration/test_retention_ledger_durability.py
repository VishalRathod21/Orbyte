# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Milestone 4.1 final follow-up: deletion-ledger durability (write-ahead purge intents).

Every boundary of the purge sequence is crashed in three ways and recovered:

* **in-process crash**: an exception that no handler catches (``Crash``, a ``BaseException``) is
  raised at the boundary; the transaction rolls back exactly as on process death;
* **SIGKILL**: a child process is stopped at the boundary and killed (TerminateProcess on Windows,
  SIGKILL on Linux; no handler runs, no cleanup) with its transaction open;
* **database connection loss**: the purge's backend is terminated at the boundary (what a database
  restart does to an open transaction); a full PostgreSQL restart is exercised by the Linux
  Compose validation (evidence/stack).

Invariants checked after every crash: nothing was deleted in Qdrant or object storage unless the
ledger already held the intent; nothing in PostgreSQL was deleted (rolled back); the retry
purges completely and records exactly one purge. Disposable containers only.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from nexus.core.purge_db import platform_context, purge_context
from nexus.modules.retention import repository as repo
from nexus.modules.retention.intents import INTENT_KIND, IntentLedger
from nexus.modules.retention.ledger import LedgerReplayer
from tests.integration.conftest import PostgresInfo, QdrantServer, S3Info
from tests.integration.gateway_support import superuser
from tests.integration.mgmt_support import Org, new_org
from tests.integration.retention_support import (
    PROCESS,
    age_deletion,
    assert_disposable,
    physical,
    purge,
    purge_env,
    purge_log,
    purge_settings,
    soft_delete_in_db,
    sql,
    sweep,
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
from tests.integration.test_retention import _hold, _marker, _release
from tests.integration.test_retention_ledger import _ledger_keys, _s3

BACKEND = Path(__file__).resolve().parents[2]

# The document purge's boundaries, in order (DocumentPurger and IntentLedger).
DOC_BOUNDARIES = (
    "claimed", "intent_opened", "ledger_written", "intent_durable", "vectors_deleted",
    "object_deleted", "finished",
)  # fmt: skip
_AFTER_LEDGER = frozenset(DOC_BOUNDARIES[2:])


class Crash(BaseException):
    """Simulated process death: no ``except Exception`` handler sees it."""


def crash_at(name: str) -> Any:
    async def hook(boundary: str) -> None:
        if boundary == name:
            raise Crash(boundary)

    return hook


@pytest.fixture(scope="module", autouse=True)
def _disposable(migrated_postgres: PostgresInfo) -> None:
    assert_disposable(migrated_postgres)


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


def _doc_with_vectors(org: Org, pg: PostgresInfo) -> str:
    """A deleted, due document whose vectors are still in Qdrant (as if the deindex message was
    lost), so every external store holds something for the purge to delete."""
    doc = ready(org, f"## Note\n\n{_marker()} closes the depot on Fridays.\n")
    soft_delete_in_db(pg, org.tenant_id, org["member"].user_id, doc)
    age_deletion(pg, doc)
    return doc


def _intents(
    s3: S3Info, tenant: uuid.UUID | None, target: str | None = None
) -> list[dict[str, Any]]:
    """The purge intents in the ledger bucket for this scope (and target record)."""
    client = _s3(s3, s3.ledger_access_key, s3.ledger_secret_key)
    scope = str(tenant) if tenant else "platform"
    prefix = f"events/{scope}/{INTENT_KIND}/"
    out = []
    for key in sorted(k for k in _ledger_keys(s3) if k.startswith(prefix)):
        body = json.loads(client.get_object(Bucket=s3.ledger_bucket, Key=key)["Body"].read())
        if target is None or body["data"].get("target_id") == target:
            out.append(body)
    return out


def _durable_rows(pg: PostgresInfo, record: str) -> int:
    rows = sql(
        pg,
        "SELECT count(*) AS n FROM retention_purge_intents "
        "WHERE record_id = $1 AND durable_at IS NOT NULL",
        uuid.UUID(record),
    )
    return int(rows[0]["n"])


def _wait_rolled_back(pg: PostgresInfo) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and sql(
        pg,
        "SELECT 1 FROM pg_stat_activity WHERE application_name = 'nexus-retention' "
        "AND state LIKE 'idle in transaction%'",
    ):
        time.sleep(0.5)


def _assert_crash_state(
    pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, org: Org, doc: str, boundary: str,
    before_points: int,
) -> None:  # fmt: skip
    """After a crash at ``boundary``: PostgreSQL rolled back; an external store lost data only
    if the ledger already held the intent; exactly the steps before the boundary happened."""
    _wait_rolled_back(pg)
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    in_ledger = len(_intents(s3, org.tenant_id, doc))
    (schedule,) = sql(
        pg, "SELECT * FROM retention_document_purges WHERE document_id = $1", uuid.UUID(doc)
    )
    assert state["chunks"] > 0, "rows are deleted only at commit"
    assert state["purged_at"] is None
    assert schedule["completed_at"] is None
    assert schedule["vectors_purged_at"] is None
    assert schedule["object_purged_at"] is None
    assert purge_log(pg, org.tenant_id, "document") == [] or all(
        r["record_id"] != uuid.UUID(doc) for r in purge_log(pg, org.tenant_id, "document")
    )
    assert _durable_rows(pg, doc) == 0, "the intent row rolled back with the transaction"
    vectors_gone = state["points"] == 0
    object_gone = not state["object"]
    # The invariant: no external deletion without the intent in the ledger.
    if vectors_gone or object_gone:
        assert in_ledger >= 1
    assert (in_ledger >= 1) == (boundary in _AFTER_LEDGER), (boundary, in_ledger)
    assert vectors_gone == (boundary in {"vectors_deleted", "object_deleted", "finished"})
    assert object_gone == (boundary in {"object_deleted", "finished"})
    assert before_points > 0


def _assert_recovered(
    pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, org: Org, doc: str, boundary: str
) -> None:
    outcome = purge(pg, s3, qdrant, org.tenant_id, doc)
    assert outcome.status == "purged", outcome
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (state["chunks"], state["object"], state["points"]) == (0, False, 0)
    assert state["purged_at"] is not None
    logged = [
        r for r in purge_log(pg, org.tenant_id, "document") if r["record_id"] == uuid.UUID(doc)
    ]
    assert len(logged) == 1, "exactly one purge record"
    # A duplicate intent (the crashed attempt's and the retry's) is harmless.
    assert len(_intents(s3, org.tenant_id, doc)) == (2 if boundary in _AFTER_LEDGER else 1)
    assert _durable_rows(pg, doc) == 1
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "completed"


# ================================================================== in-process crash


@pytest.mark.parametrize("boundary", DOC_BOUNDARIES)
def test_a_crash_at_every_document_boundary_is_recovered_and_never_deletes_before_the_ledger(
    boundary: str, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _doc_with_vectors(org, pg)
    before = physical(pg, s3, qdrant, org.tenant_id, doc)["points"]
    with pytest.raises(Crash):
        purge(pg, s3, qdrant, org.tenant_id, doc, boundary=crash_at(boundary))
    _assert_crash_state(pg, s3, qdrant, org, doc, boundary, before)
    _assert_recovered(pg, s3, qdrant, org, doc, boundary)


def test_a_crash_after_commit_before_the_confirmation_leaves_the_outbox_to_finish_it(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """Committed, then the process dies before the ``purged`` confirmation reaches the ledger: the
    purge is complete, the intent is in the ledger, and the confirmation waits in the outbox."""
    pg = migrated_postgres
    doc = _doc_with_vectors(org, pg)
    with pytest.raises(Crash):
        purge(pg, s3, qdrant, org.tenant_id, doc, boundary=crash_at("committed"))
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (state["chunks"], state["object"], state["points"]) == (0, False, 0)
    assert len(_intents(s3, org.tenant_id, doc)) == 1
    queued = sql(
        pg,
        "SELECT kind FROM retention_ledger_outbox WHERE record_id = $1 AND kind = 'purged'",
        uuid.UUID(doc),
    )
    assert queued == [{"kind": "purged"}]


# ================================================================== SIGKILL

_CHILD = r"""
import asyncio, json, sys, uuid
sys.path.insert(0, sys.argv[2])
from tests.conftest import build_settings
from nexus.core.container import Container
from nexus.core.purge_db import create_purge_database
from nexus.core.storage import S3ObjectStorage
from nexus.modules.retention.purger import DocumentPurger

cfg = json.loads(sys.argv[1])

async def stop_at(name):
    if name == cfg["boundary"]:
        print("AT " + name, flush=True)   # the transaction is open; wait to be killed
        await asyncio.sleep(3600)

async def main():
    settings = build_settings(**cfg["settings"])
    container = await Container.create(settings)
    db = create_purge_database(settings)
    ledger = S3ObjectStorage.ledger_from_settings(settings)
    await ledger.open()
    purger = DocumentPurger(db, container.storage, container.vectors, ledger=ledger,
                            process="child:1", boundary=stop_at)
    await purger.purge(uuid.UUID(cfg["tenant"]), uuid.UUID(cfg["document"]))

asyncio.run(main())
"""


def _child_settings(pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer) -> dict[str, Any]:
    settings = purge_settings(pg, s3, qdrant)

    def secret(value: Any) -> Any:
        return value.get_secret_value() if value is not None else None

    return {
        "database_url": pg.app_url,
        "purge_database_url": pg.purge_url,
        "s3_endpoint_url": settings.s3_endpoint_url,
        "s3_bucket": settings.s3_bucket,
        "s3_access_key_id": secret(settings.s3_access_key_id),
        "s3_secret_access_key": secret(settings.s3_secret_access_key),
        "qdrant_url": settings.qdrant_url,
        "qdrant_access": "admin",
        "qdrant_api_key": secret(settings.qdrant_api_key),
        "retention_ledger_bucket": s3.ledger_bucket,
        "retention_ledger_access_key_id": s3.ledger_access_key,
        "retention_ledger_secret_access_key": s3.ledger_secret_key,
    }


@pytest.mark.parametrize(
    "boundary",
    ["ledger_written", "intent_durable", "vectors_deleted", "object_deleted", "finished"],
)
def test_sigkill_at_every_boundary_after_the_ledger_write_is_recovered(
    boundary: str, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _doc_with_vectors(org, pg)
    before = physical(pg, s3, qdrant, org.tenant_id, doc)["points"]
    cfg = json.dumps(
        {
            "settings": _child_settings(pg, s3, qdrant), "tenant": str(org.tenant_id),
            "document": doc, "boundary": boundary,
        }
    )  # fmt: skip
    child = subprocess.Popen(  # noqa: S603 - fixed argv
        [sys.executable, "-c", _CHILD, cfg, str(BACKEND)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
    )
    try:
        line = child.stdout.readline() if child.stdout else ""
        assert line.strip() == f"AT {boundary}", (line, child.stderr.read() if child.stderr else "")
        # Mid-purge, the row is locked by the child: a duplicate delivery is "busy".
        assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "busy"
        child.kill()
        child.wait(30)
    finally:
        if child.poll() is None:
            child.kill()
    _assert_crash_state(pg, s3, qdrant, org, doc, boundary, before)
    _assert_recovered(pg, s3, qdrant, org, doc, boundary)


# ================================================================== database connection loss


@pytest.mark.parametrize(
    "boundary", ["intent_opened", "ledger_written", "vectors_deleted", "object_deleted", "finished"]
)
def test_losing_the_database_at_every_boundary_rolls_back_and_is_recovered(
    boundary: str, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """The purge's PostgreSQL backend is terminated at the boundary (as by a database restart):
    the next statement (or the commit) fails, the server has rolled everything back."""
    pg = migrated_postgres
    doc = _doc_with_vectors(org, pg)
    before = physical(pg, s3, qdrant, org.tenant_id, doc)["points"]
    terminated: list[int] = []

    async def drop(name: str) -> None:
        if name != boundary:
            return
        async with superuser(pg) as conn:
            rows = await conn.fetch(
                "SELECT pg_terminate_backend(pid) AS ok FROM pg_stat_activity "
                "WHERE application_name = 'nexus-retention' "
                "AND state LIKE 'idle in transaction%'"
            )
        terminated.extend(1 for r in rows if r["ok"])

    with pytest.raises(Exception):  # noqa: B017, PT011 - the driver's connection error
        purge(pg, s3, qdrant, org.tenant_id, doc, boundary=drop)
    assert terminated == [1]
    # The ledger write after "intent_opened" may still have happened (it needs no database);
    # the state matches the last boundary that had external effects.
    effective = "ledger_written" if boundary == "intent_opened" else boundary
    if boundary == "intent_opened" and not _intents(s3, org.tenant_id, doc):
        effective = "intent_opened"
    _assert_crash_state(pg, s3, qdrant, org, doc, effective, before)
    _assert_recovered(pg, s3, qdrant, org, doc, effective)


# ================================================================== ledger unavailable


class _DownLedger:
    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def put(self, *args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("ledger store unreachable")

    async def get(self, key: str) -> bytes:
        raise ConnectionError("ledger store unreachable")

    async def head(self, key: str) -> Any:
        raise ConnectionError("ledger store unreachable")

    async def list_keys(self, prefix: str) -> list[str]:
        raise ConnectionError("ledger store unreachable")


class _LyingLedger(_DownLedger):
    """Accepts the write but reads back something else (a store that lost or altered it)."""

    async def put(self, *args: Any, **kwargs: Any) -> Any:
        return await self.inner.put(*args, **kwargs)

    async def get(self, key: str) -> bytes:
        return b'{"v": 1}'


@pytest.mark.parametrize("ledger", [_DownLedger, _LyingLedger])
def test_with_the_ledger_unavailable_a_document_purge_deletes_nothing(
    ledger: type, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    doc = _doc_with_vectors(org, pg)
    before = physical(pg, s3, qdrant, org.tenant_id, doc)
    outcome = purge(pg, s3, qdrant, org.tenant_id, doc, ledger=ledger)
    assert (outcome.status, outcome.error_code) == ("failed", "ledger_unavailable")
    after = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (after["chunks"], after["object"], after["points"]) == (
        before["chunks"], True, before["points"],
    )  # fmt: skip
    assert after["purged_at"] is None
    (row,) = sql(
        pg, "SELECT * FROM retention_document_purges WHERE document_id = $1", uuid.UUID(doc)
    )
    assert (row["attempts"], row["last_error"]) == (1, "ledger_unavailable")
    assert _durable_rows(pg, doc) == 0
    # Back online: the retry (once its backoff is over) completes.
    sql(
        pg,
        "UPDATE retention_document_purges SET next_attempt_at = NULL WHERE document_id = $1",
        uuid.UUID(doc),
        replica=True,
    )
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "purged"


def _old_conversation(org: Org, pg: PostgresInfo, days: float = 91) -> uuid.UUID:
    resp = org.post("/v1/conversations", "member", json={})
    assert resp.status_code == 201, resp.text
    conv = uuid.UUID(resp.json()["id"])
    sql(
        pg,
        "UPDATE conversations SET updated_at = clock_timestamp() - make_interval(secs => $2) "
        "WHERE id = $1",
        conv,
        days * 86400,
        replica=True,
    )
    return conv


def _exists(pg: PostgresInfo, conv: uuid.UUID) -> bool:
    return bool(sql(pg, "SELECT 1 FROM conversations WHERE id = $1", conv))


def test_with_the_ledger_unavailable_the_sweep_expires_nothing(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    conv = _old_conversation(org, pg)
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id, ledger=_DownLedger)
    assert report.conversations == 0
    assert any("conversations:LedgerUnavailableError" in e for e in report.errors), report.errors
    assert _exists(pg, conv)
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).conversations == 1
    assert not _exists(pg, conv)


# ================================================================== database enforcement


def _sqlstate(exc: DBAPIError) -> str:
    return str(getattr(exc.orig, "sqlstate", "") or getattr(exc.orig, "pgcode", ""))


def test_the_database_refuses_every_destructive_step_without_a_durable_intent(
    org: Org, other_org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    conv = _old_conversation(org, pg)
    _old_conversation(other_org, pg)
    doc = _doc_with_vectors(org, pg)

    async def go() -> list[str]:
        states: list[str] = []
        async with purge_env(pg, s3, qdrant) as env:
            ctx = purge_context(org.tenant_id)

            async def refused(call: Any) -> None:
                with pytest.raises(DBAPIError) as info:
                    async with env.db.scoped(ctx) as session:
                        await call(session)
                states.append(_sqlstate(info.value))

            # 1. an unknown intent;
            await refused(lambda s: repo.purge_conversations(s, uuid.uuid4(), 10, PROCESS))
            # 2. an intent that exists but was never made durable (its ledger write not verified);
            async with env.db.scoped(ctx) as session:
                opened = await repo.intent_open(session, "conversation", None)
            assert opened["status"] == "open"
            pending = uuid.UUID(str(opened["intent_id"]))
            await refused(lambda s: repo.purge_conversations(s, pending, 10, PROCESS))
            # 3. a durable intent of another class;
            async with env.db.scoped(ctx) as session:
                durable = await IntentLedger(env.ledger).open(session, "conversation")
            assert durable is not None
            await refused(lambda s: repo.purge_agent_runs(s, durable.id, 10, PROCESS))
            # 4. a durable intent of another workspace;
            other_ctx = purge_context(other_org.tenant_id)
            with pytest.raises(DBAPIError) as info:
                async with env.db.scoped(other_ctx) as session:
                    await repo.purge_conversations(session, durable.id, 10, PROCESS)
            states.append(_sqlstate(info.value))

            # 5. a document step and a document finish without the document's intent;
            async def step(s: Any) -> None:
                claim = await repo.claim_document(s, uuid.UUID(doc))
                assert claim.claimed
                await repo.record_step(s, uuid.UUID(doc), "vectors")

            await refused(step)
            # 6. erasure without a user intent (platform context).
            with pytest.raises(DBAPIError) as info:
                async with env.db.scoped(platform_context()) as session:
                    await repo.pseudonymise_user(
                        session, uuid.uuid4(), org["viewer"].user_id, PROCESS
                    )
            states.append(_sqlstate(info.value))
        return states

    assert asyncio.run(go()) == ["NXR05"] * 6
    assert _exists(pg, conv), "nothing was purged"
    assert physical(pg, s3, qdrant, org.tenant_id, doc)["chunks"] > 0


@pytest.fixture
def other_org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "member"))


# ================================================================== age-based classes


@pytest.mark.parametrize(
    "boundary",
    ["intent_opened", "ledger_written", "intent_durable", "intent_committed", "batch_committed"],
)
def test_a_crash_at_every_sweep_boundary_is_recovered(
    boundary: str, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    conv = _old_conversation(org, pg)
    with pytest.raises(Crash):
        sweep(pg, s3, qdrant, tenant=org.tenant_id, boundary=crash_at(boundary))
    in_ledger = _intents(s3, org.tenant_id)
    assert bool(in_ledger) == (boundary != "intent_opened")
    deleted = boundary == "batch_committed"
    assert _exists(pg, conv) is not deleted
    if deleted:  # the intent was in the ledger before the batch deleted anything
        assert in_ledger
        assert in_ledger[0]["data"]["data_class"] == "conversation"
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).errors == []
    assert not _exists(pg, conv)
    logged = [r for r in purge_log(pg, org.tenant_id, "conversation") if r["record_id"] == conv]
    assert len(logged) == 1


def test_a_hold_placed_between_the_intent_and_the_batch_still_wins(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    conv = _old_conversation(org, pg)
    placed: list[uuid.UUID] = []

    async def hold_now(name: str) -> None:
        if name == "intent_committed" and not placed:
            await asyncio.to_thread(lambda: placed.append(_hold(pg, org.tenant_id, "tenant")))

    report = sweep(pg, s3, qdrant, tenant=org.tenant_id, boundary=hold_now)
    assert placed
    assert report.conversations == 0
    assert _intents(s3, org.tenant_id), "the intent was written ..."
    assert _exists(pg, conv), "... but the hold, checked again by the batch, won"
    _release(pg, placed[0])
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).conversations == 1


def test_concurrent_sweeps_purge_each_record_once(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    convs = {_old_conversation(org, pg) for _ in range(6)}
    errors: list[BaseException] = []

    def run() -> None:
        try:
            sweep(pg, s3, qdrant, tenant=org.tenant_id)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert errors == []
    assert not any(_exists(pg, c) for c in convs)
    logged = [r["record_id"] for r in purge_log(pg, org.tenant_id, "conversation")]
    assert sorted(logged) == sorted(convs), "each conversation purged and recorded exactly once"


# ================================================================== recovery from the ledger


def _now(pg: PostgresInfo) -> datetime:
    t: datetime = sql(pg, "SELECT clock_timestamp() AS t")[0]["t"]
    return t


def _replay(pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, since: datetime) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        async with purge_env(pg, s3, qdrant) as env:
            replayer = LedgerReplayer(env.db, env.ledger, process=PROCESS)
            return (await replayer.replay(since=since)).as_dict()

    return asyncio.run(go())


def test_a_restored_database_that_lost_the_deletion_is_purged_again_from_the_intent(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """The database is restored to before the document was even deleted, and the deletion's own
    ledger event never left the outbox. The purge intent, written before anything was deleted,
    is enough: replay deletes the document again (original time and author) and purges it."""
    pg = migrated_postgres
    since = _now(pg)
    doc = _doc_with_vectors(org, pg)
    (original,) = sql(pg, "SELECT deleted_at FROM documents WHERE id = $1", uuid.UUID(doc))
    with pytest.raises(Crash):  # intent durable in the ledger; then the database is lost
        purge(pg, s3, qdrant, org.tenant_id, doc, boundary=crash_at("intent_durable"))
    _wait_rolled_back(pg)
    # "Restore" to before the deletion: not deleted, not scheduled, its event never exported.
    uid = uuid.UUID(doc)
    sql(pg, "DELETE FROM retention_ledger_outbox WHERE record_id = $1", uid, replica=True)
    sql(pg, "DELETE FROM retention_document_purges WHERE document_id = $1", uid, replica=True)
    # (the document was uploaded before its deletion, as in reality: its upload time moves back
    # with it, since the test aged the deletion by seven days)
    sql(
        pg,
        "UPDATE documents SET deleted_at = NULL, deleted_by_type = NULL, deleted_by_user_id = NULL,"
        " deleted_by_api_key_id = NULL, created_at = created_at - interval '8 days' WHERE id = $1",
        uid,
        replica=True,
    )
    assert not [k for k in _ledger_keys(s3) if k.endswith(f"/document.deleted/{doc}.json")]
    report = _replay(pg, s3, qdrant, since)
    assert report["outcomes"].get(f"{INTENT_KIND}:due") == 1, report
    (row,) = sql(pg, "SELECT deleted_at, deleted_by_type FROM documents WHERE id = $1", uid)
    assert row["deleted_at"] == original["deleted_at"]
    assert row["deleted_by_type"] == "user"
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).documents == {"purged": 1}
    state = physical(pg, s3, qdrant, org.tenant_id, doc)
    assert (state["chunks"], state["object"], state["points"]) == (0, False, 0)


def test_an_age_based_intent_is_replayed_with_its_own_cutoff_and_a_hold_still_wins(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """A workspace shortened conversation retention to 30 days; the sweep wrote its intent; the
    database was then restored from before (90 days again). Replay applies the intent's own cut-off
    (bounded by the platform minimum), unless the restored database holds the workspace."""
    pg = migrated_postgres
    since = _now(pg)
    conv = _old_conversation(org, pg, days=40)
    owner = org._h("owner")
    assert org.client.put("/v1/retention", headers=owner, json={"conversation_days": 30}).is_success
    with pytest.raises(Crash):
        sweep(pg, s3, qdrant, tenant=org.tenant_id, boundary=crash_at("intent_committed"))
    (intent,) = _intents(s3, org.tenant_id)
    assert intent["data"]["payload"]["policy_days"] == 30
    # "Restore": the settings from before, and no trace of the intent in the database.
    assert org.client.put("/v1/retention", headers=owner, json={"conversation_days": 90}).is_success
    sql(pg, "DELETE FROM retention_purge_intents WHERE tenant_id = $1", org.tenant_id, replica=True)
    assert sweep(pg, s3, qdrant, tenant=org.tenant_id).conversations == 0  # 40 < 90 days
    hold = _hold(pg, org.tenant_id, "tenant")
    _replay(pg, s3, qdrant, since)
    assert _exists(pg, conv), "the restored hold wins over the replayed intent"
    _release(pg, hold)
    report = _replay(pg, s3, qdrant, since)
    assert report["outcomes"].get(f"{INTENT_KIND}:conversation:records") == 1, report
    assert not _exists(pg, conv)
    # Replaying the same ledger again (duplicate records) changes nothing.
    again = _replay(pg, s3, qdrant, since)
    assert again["outcomes"].get(f"{INTENT_KIND}:conversation:records", 0) == 0
    assert (
        len([r for r in purge_log(pg, org.tenant_id, "conversation") if r["record_id"] == conv])
        == 1
    )


def test_a_replayed_intent_never_purges_more_recent_than_the_platform_minimum(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """An intent restored with a forged cut-off of "now" still cannot purge a conversation younger
    than the platform minimum (7 days) for its class."""
    pg = migrated_postgres
    young = _old_conversation(org, pg, days=3)
    older = _old_conversation(org, pg, days=8)

    async def go() -> int:
        async with purge_env(pg, s3, qdrant) as env:
            ctx = purge_context(org.tenant_id)
            forged = uuid.uuid4()
            async with env.db.scoped(ctx) as session:
                await repo.intent_restore(
                    session, forged, "conversation",
                    {"cutoff": _now_iso(), "deleted_cutoff": _now_iso(), "policy_days": 0},
                )  # fmt: skip
            async with env.db.scoped(ctx) as session:
                return await repo.purge_conversations(session, forged, 50, PROCESS)

    assert asyncio.run(go()) == 1
    assert _exists(pg, young)
    assert not _exists(pg, older)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()
