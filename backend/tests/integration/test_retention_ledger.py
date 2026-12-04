# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Milestone 4.1 closure: the dedicated deletion-ledger bucket, its durable outbox, restore with an
older document-bucket snapshot, the 7-day grace for deleted conversations, and excerpt removal.

Disposable containers only (``assert_disposable``).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import subprocess
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.retention.ledger import LedgerReplayer, LedgerWriter, event_key
from tests.integration.conftest import PostgresInfo, QdrantServer, S3Info
from tests.integration.mgmt_support import Org, new_org
from tests.integration.retention_support import (
    PROCESS,
    age_deletion,
    assert_disposable,
    physical,
    purge,
    purge_env,
    purge_log,
    sql,
    sweep,
)
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    held,
    make_agent,
    worker,
)
from tests.integration.test_approvals import (  # noqa: F401 - shared fixtures and helpers
    DELETE,
    execute,
    mcp,
    reply,
    resumed,
    runner,
)
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    _release_result_subscriptions,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)


@pytest.fixture(scope="module", autouse=True)
def _disposable(migrated_postgres: PostgresInfo) -> None:
    assert_disposable(migrated_postgres)


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(
        client, with_roles=("owner", "admin", "developer", "member", "approver", "viewer")
    )


def _s3(s3: S3Info, key: str, secret: str) -> Any:
    return boto3.client(
        "s3", endpoint_url=s3.endpoint_url, aws_access_key_id=key, aws_secret_access_key=secret,
        region_name="us-east-1",
        config=BotoConfig(s3={"addressing_style": "path"}, signature_version="s3v4"),
    )  # fmt: skip


def _flush(pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, *, url: str | None = None) -> int:
    async def go() -> int:
        async with purge_env(pg, s3, qdrant, url=url) as env:
            return await LedgerWriter(env.db, env.ledger).flush()

    return asyncio.run(go())


def _ledger_keys(s3: S3Info) -> set[str]:
    client = _s3(s3, s3.ledger_access_key, s3.ledger_secret_key)
    keys: set[str] = set()
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=s3.ledger_bucket):
        keys |= {item["Key"] for item in page.get("Contents", [])}
    return keys


def _outbox(pg: PostgresInfo) -> list[dict[str, Any]]:
    return sql(pg, "SELECT kind, record_id, tenant_id FROM retention_ledger_outbox ORDER BY id")


# ================================================================== the ledger bucket


def test_the_ledger_bucket_has_its_own_identity(s3: S3Info) -> None:
    app = _s3(s3, s3.app_access_key, s3.app_secret_key)
    ledger = _s3(s3, s3.ledger_access_key, s3.ledger_secret_key)
    ledger.put_object(Bucket=s3.ledger_bucket, Key="probe/ledger.json", Body=b"{}")
    app.put_object(Bucket=s3.bucket, Key="probe/app.txt", Body=b"x")
    # The document bucket's identity can't read, list, write or delete in the ledger ...
    denied: list[Callable[[], Any]] = [
        lambda: app.get_object(Bucket=s3.ledger_bucket, Key="probe/ledger.json"),
        lambda: app.list_objects_v2(Bucket=s3.ledger_bucket),
        lambda: app.put_object(Bucket=s3.ledger_bucket, Key="probe/x", Body=b"x"),
        lambda: app.delete_object(Bucket=s3.ledger_bucket, Key="probe/ledger.json"),
        # ... and the ledger identity can't touch documents.
        lambda: ledger.get_object(Bucket=s3.bucket, Key="probe/app.txt"),
        lambda: ledger.put_object(Bucket=s3.bucket, Key="probe/y", Body=b"y"),
    ]
    for call in denied:
        with pytest.raises(ClientError):
            call()
    assert (
        ledger.get_object(Bucket=s3.ledger_bucket, Key="probe/ledger.json")["Body"].read() == b"{}"
    )


def test_the_ledger_refuses_the_document_bucket_or_its_credentials(
    migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    from nexus.core.config import ConfigurationError
    from nexus.core.storage import S3ObjectStorage
    from tests.integration.retention_support import purge_settings

    pg = migrated_postgres
    for extra in (
        {"retention_ledger_bucket": None},
        {"retention_ledger_bucket": s3.bucket},
        {"retention_ledger_access_key_id": s3.app_access_key},
    ):
        with pytest.raises(ConfigurationError):
            S3ObjectStorage.ledger_from_settings(purge_settings(pg, s3, qdrant, **extra))


# ================================================================== durable outbox


def test_every_deletion_is_queued_in_its_own_transaction_and_written_after_verification(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    _flush(pg, s3, qdrant)  # start from an empty queue
    doc = ready(org, "## Note\n\nQueued with its deletion.\n")
    conversation = org.post("/v1/conversations", "member", json={}).json()["id"]
    key = org.post("/v1/api-keys", "owner", json={"name": "k", "role": "member"}).json()
    assert org.delete(f"/v1/documents/{doc}", "member").status_code == 204
    assert org.delete(f"/v1/conversations/{conversation}", "member").status_code == 204
    assert org.delete(f"/v1/api-keys/{key['api_key']['id']}", "owner").status_code == 204
    queued = {(r["kind"], str(r["record_id"])) for r in _outbox(pg)}
    assert {("document.deleted", doc), ("conversation.deleted", conversation),
            ("api_key.revoked", key["api_key"]["id"])} <= queued  # fmt: skip

    # A ledger store that fails: nothing is dequeued, nothing is lost.
    class Failing:
        async def put(self, *_: Any, **__: Any) -> Any:
            raise ConnectionError("ledger bucket down (injected)")

        async def head(self, _: str) -> Any:
            return None

    async def failing_flush() -> None:
        async with purge_env(pg, s3, qdrant) as env:
            await LedgerWriter(env.db, Failing()).flush()  # type: ignore[arg-type]

    with pytest.raises(ConnectionError):
        asyncio.run(failing_flush())
    assert {(r["kind"], str(r["record_id"])) for r in _outbox(pg)} == queued

    # Two writers at once (two retention workers): disjoint batches, everything written once.
    async def concurrent() -> list[int]:
        async with purge_env(pg, s3, qdrant) as one, purge_env(pg, s3, qdrant) as two:
            return list(await asyncio.gather(
                LedgerWriter(one.db, one.ledger).flush(), LedgerWriter(two.db, two.ledger).flush()
            ))  # fmt: skip

    counts = asyncio.run(concurrent())
    assert sum(counts) == len(queued)
    assert _outbox(pg) == []
    keys = _ledger_keys(s3)
    assert event_key(org.tenant_id, "document.deleted", uuid.UUID(doc), {}) in keys
    assert event_key(org.tenant_id, "conversation.deleted", uuid.UUID(conversation), {}) in keys
    assert event_key(org.tenant_id, "api_key.revoked", uuid.UUID(key["api_key"]["id"]), {}) in keys
    # The events hold ids and times, never content.
    obj = _s3(s3, s3.ledger_access_key, s3.ledger_secret_key).get_object(
        Bucket=s3.ledger_bucket,
        Key=event_key(org.tenant_id, "document.deleted", uuid.UUID(doc), {}),
    )
    event = json.loads(obj["Body"].read())
    assert event["kind"] == "document.deleted"
    assert "Queued with" not in json.dumps(event)


# ================================================================== restore (closure B and D)


def _docker(container: str, *args: str, stdin: bytes | None = None, env: dict[str, str]) -> bytes:
    flags = [arg for k, v in env.items() for arg in ("-e", f"{k}={v}")]
    result = subprocess.run(  # noqa: S603 - fixed argv
        ["docker", "exec", "-i", *flags, container, *args],  # noqa: S607
        input=stdin, capture_output=True, check=False, timeout=300,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-2000:]
    return result.stdout


def _snapshot(s3: S3Info) -> dict[str, bytes]:
    """The document bucket as it is now (an object-level snapshot)."""
    client = _s3(s3, s3.admin_access_key, s3.admin_secret_key)
    objects: dict[str, bytes] = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket):
        for item in page.get("Contents", []):
            objects[item["Key"]] = client.get_object(Bucket=s3.bucket, Key=item["Key"])[
                "Body"
            ].read()
    return objects


def _restore_bucket(s3: S3Info, snapshot: dict[str, bytes]) -> None:
    """Restore the document bucket from the snapshot: the purged original comes back."""
    client = _s3(s3, s3.admin_access_key, s3.admin_secret_key)
    for key, body in snapshot.items():
        client.put_object(Bucket=s3.bucket, Key=key, Body=body)


def test_restoring_the_database_and_an_older_document_bucket_never_brings_purged_content_back(  # noqa: PLR0915 - one scenario, end to end
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    """1. backup (pg_dump) and a document-bucket snapshot; 2. after them: a document deleted and
    purged, an API key revoked, a member removed; the ledger records each in its own bucket;
    3. the database AND the document bucket are restored from the older copies; the ledger is
    kept; 4. replay + sweep before any traffic; 5. nothing purged is reachable, the revocations
    hold, every session ended, and the membership is listed for the operator."""
    pg = migrated_postgres
    container = assert_disposable(pg)
    su = {"PGPASSWORD": pg.superuser_password}
    marker = f"LEDGERMARK{uuid.uuid4().hex}"
    doc = ready(org, f"## Secret\n\n{marker} quarterly numbers.\n", name="secret.md")
    key = org.post("/v1/api-keys", "owner", json={"name": "ci", "role": "member"}).json()["api_key"]
    member = org["viewer"]
    # The document was uploaded well before its deletion (8 days before the backup).
    sql(pg, "UPDATE documents SET created_at = created_at - interval '8 days' WHERE id = $1",
        uuid.UUID(doc), replica=True)  # fmt: skip
    _flush(pg, s3, qdrant)

    dump = _docker(container, "pg_dump", "-U", "postgres", "-d", "nexus", "-Fc", env=su)
    snapshot = _snapshot(s3)
    backup_time = datetime.now(UTC)
    storage_key = physical(pg, s3, qdrant, org.tenant_id, doc)["storage_key"]
    assert snapshot[storage_key].decode().count(marker) == 1

    # After the backup.
    assert org.delete(f"/v1/documents/{doc}", "member").status_code == 204
    # The grace period elapses: the deletion (and its queued ledger event) is 7 days old.
    age_deletion(pg, doc)
    sql(pg, "UPDATE retention_ledger_outbox AS o SET at = s.deleted_at, "
            "data = jsonb_set(o.data, '{eligible_at}', to_jsonb(s.eligible_at)) "
            "FROM retention_document_purges AS s "
            "WHERE o.kind = 'document.deleted' AND o.record_id = s.document_id "
            "AND s.document_id = $1", uuid.UUID(doc), replica=True)  # fmt: skip
    assert purge(pg, s3, qdrant, org.tenant_id, doc).status == "purged"
    assert org.delete(f"/v1/api-keys/{key['id']}", "owner").status_code == 204
    assert org.delete(f"/v1/members/{member.membership_id}", "owner").status_code == 204
    _flush(pg, s3, qdrant)
    ledger = _ledger_keys(s3)
    for kind, record, data in (
        ("document.deleted", doc, {}), ("purged", doc, {"data_class": "document"}),
        ("api_key.revoked", key["id"], {}), ("membership.revoked", str(member.membership_id), {}),
    ):  # fmt: skip
        assert event_key(org.tenant_id, kind, uuid.UUID(record), data) in ledger, kind

    # The disaster: database and document bucket restored from the older copies; ledger intact.
    restored = f"nexus_restore_{secrets.token_hex(4)}"
    _docker(container, "createdb", "-U", "postgres", restored, env=su)
    try:
        _docker(container, "pg_restore", "-U", "postgres", "-d", restored, "--exit-on-error",
                stdin=dump, env=su)  # fmt: skip
        _restore_bucket(s3, snapshot)
        rpg = PostgresInfo(pg.host, pg.port, restored, pg.superuser_password, pg.owner_password,
                           pg.app_password, pg.purge_password)  # fmt: skip
        assert _snapshot(s3)[storage_key].decode().count(marker) == 1  # the original is back
        assert sql(rpg, "SELECT deleted_at FROM documents WHERE id = $1",
                   uuid.UUID(doc))[0]["deleted_at"] is None  # fmt: skip
        assert sql(rpg, "SELECT count(*) AS n FROM auth_sessions WHERE tenant_id = $1 "
                        "AND revoked_at IS NULL", org.tenant_id)[0]["n"] > 0  # fmt: skip

        async def replay() -> Any:
            async with purge_env(pg, s3, qdrant, url=rpg.purge_url) as env:
                return await LedgerReplayer(env.db, env.ledger, process=PROCESS).replay(
                    since=backup_time - timedelta(days=8)
                )

        report = asyncio.run(replay())
        assert report.outcomes["document.deleted:reapplied"] >= 1, report
        assert report.outcomes["purged:due"] >= 1, report
        assert report.outcomes["api_key.revoked:reapplied"] >= 1, report
        assert {"action": "remove_member", "tenant_id": str(org.tenant_id),
                "membership_id": str(member.membership_id),
                "user_id": str(member.user_id)} in report.operator_actions  # fmt: skip
        swept = sweep(pg, s3, qdrant, tenant=org.tenant_id, url=rpg.purge_url)
        assert swept.documents.get("purged") == 1, swept

        # Nothing purged is reachable again: rows, the restored object, vectors.
        assert sql(rpg, "SELECT count(*) AS n FROM document_chunks WHERE document_id = $1",
                   uuid.UUID(doc))[0]["n"] == 0  # fmt: skip
        (row,) = sql(rpg, "SELECT deleted_at, purged_at, filename FROM documents WHERE id = $1",
                     uuid.UUID(doc))  # fmt: skip
        assert row["deleted_at"] is not None
        assert row["purged_at"] is not None
        assert row["filename"] == "purged"
        assert storage_key not in _snapshot(s3)  # deleted again from the restored bucket
        assert physical(pg, s3, qdrant, org.tenant_id, doc)["points"] == 0
        assert not any(marker.encode() in body for body in _snapshot(s3).values())
        # The revocations hold, and every session of the workspace ended.
        assert sql(rpg, "SELECT revoked_at FROM api_keys WHERE id = $1",
                   uuid.UUID(key["id"]))[0]["revoked_at"] is not None  # fmt: skip
        assert sql(rpg, "SELECT count(*) AS n FROM auth_sessions WHERE tenant_id = $1 "
                        "AND revoked_at IS NULL", org.tenant_id)[0]["n"] == 0  # fmt: skip
        assert report.sessions_revoked > 0
    finally:
        _docker(container, "dropdb", "-U", "postgres", "--force", restored, env=su)


# ================================================================== closure A.2 and A.3


def test_a_conversation_its_user_deleted_is_purged_seven_days_later(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    early, due, kept = (uuid.UUID(org.post("/v1/conversations", "member", json={}).json()["id"])
                        for _ in range(3))  # fmt: skip
    for conversation in (early, due):
        assert org.delete(f"/v1/conversations/{conversation}", "member").status_code == 204
    sql(pg, "UPDATE conversations SET deleted_at = clock_timestamp() - interval '6 days 23 hours' "
            "WHERE id = $1", early, replica=True)  # fmt: skip
    sql(pg, "UPDATE conversations SET deleted_at = clock_timestamp() - interval '7 days 1 second' "
            "WHERE id = $1", due, replica=True)  # fmt: skip
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.conversations == 1
    left = {r["id"] for r in sql(pg, "SELECT id FROM conversations WHERE id = ANY($1)",
                                 [early, due, kept])}  # fmt: skip
    assert left == {early, kept}
    (logged,) = [r for r in purge_log(pg, org.tenant_id, "conversation") if r["record_id"] == due]
    assert logged["reason"] == "conversation_deleted"
    assert logged["policy_days"] == 7


def test_a_purge_ends_an_unfinished_run_that_holds_copies_of_the_documents_text(
    client: Any, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer,
    mcp: Any, held: list[uuid.UUID],
) -> None:  # fmt: skip
    pg = migrated_postgres
    marker = f"EXCERPTMARK{uuid.uuid4().hex}"
    doc = ready(org, f"## Revenue\n\nRegional revenue {marker} grew in the north.\n")
    tool = org.post("/v1/tools", "developer", json={"server": "wiki", "tool": "delete_page"})
    agent = make_agent(org, template="tool_loop",
                       config={"tools": ["search_documents", tool.json()["ref"]]})  # fmt: skip
    from tests.integration.test_agents import start

    run = start(org, agent["id"], "Find the revenue note, then remove the old VPN page").json()
    script = FakeProvider([
        reply('{"tool": "search_documents", "arguments": {"query": "regional revenue north"}}'),
        reply(DELETE),
    ])  # fmt: skip
    result = execute(client, org, runner(client, mcp, script), run["id"])
    assert result["status"] == "awaiting_approval", result
    (paused,) = sql(pg, "SELECT checkpoint::text AS cp FROM agent_runs WHERE id = $1",
                    uuid.UUID(run["id"]))  # fmt: skip
    assert marker in paused["cp"]  # the passage was copied into the run's checkpoint

    assert org.delete(f"/v1/documents/{doc}", "member").status_code == 204
    age_deletion(pg, doc)
    outcome = purge(pg, s3, qdrant, org.tenant_id, doc)
    assert outcome.status == "purged"
    assert outcome.details["runs_ended"] == 1
    (row,) = sql(pg, "SELECT status, error_code, checkpoint FROM agent_runs WHERE id = $1",
                 uuid.UUID(run["id"]))  # fmt: skip
    assert (row["status"], row["error_code"], row["checkpoint"]) == (
        "failed",
        "source_purged",
        None,
    )
    approvals = sql(pg, "SELECT status, arguments, outcome_result FROM approval_requests "
                        "WHERE run_id = $1", uuid.UUID(run["id"]))  # fmt: skip
    assert approvals
    assert all(
        a["status"] == "cancelled" and a["arguments"] is None and a["outcome_result"] is None
        for a in approvals
    )
    # No copy of the purged text is left anywhere in the run's records.
    leftovers = sql(pg, "SELECT 1 FROM agent_run_events WHERE run_id = $1 AND payload::text "
                        "LIKE '%' || $2 || '%'", uuid.UUID(run["id"]), marker)  # fmt: skip
    assert leftovers == []
