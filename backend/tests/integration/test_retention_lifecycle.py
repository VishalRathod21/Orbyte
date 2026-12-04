# ruff: noqa: F811 - pytest fixtures imported from the shared test modules
"""Milestone 4.1: the other retention classes, member removal, erasure, settings, backup/restore and
the migration's upgrade/downgrade.

Disposable containers only (``assert_disposable``; the downgrade test starts its own).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from alembic import command
from testcontainers.postgres import PostgresContainer

from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.retention.erasure import ErasureRefusedError, UserEraser
from nexus.modules.retention.policy import email_pseudonym
from tests.integration import conftest as integration_conftest
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    alembic_config,
    run_bootstrap,
)
from tests.integration.mgmt_support import Org, new_org
from tests.integration.retention_support import (
    PROCESS,
    assert_disposable,
    purge_env,
    purge_log,
    sql,
    sweep,
)
from tests.integration.test_agents import (  # noqa: F401 - shared fixtures and helpers
    held,
    make_agent,
    run_directly,
    start,
    worker,
)
from tests.integration.test_approvals import (  # noqa: F401 - shared fixtures and helpers
    mcp,
    paused_run,
    resumed,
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


def _ago(pg: PostgresInfo, table: str, column: str, row_id: uuid.UUID, days: float) -> None:
    sql(
        pg,
        f"UPDATE {table} SET {column} = clock_timestamp() - make_interval(secs => $2) "
        "WHERE id = $1",
        row_id,
        days * 86400,
        replica=True,
    )


def _conversation(org: Org, who: str = "member") -> uuid.UUID:
    resp = org.post("/v1/conversations", who, json={})
    assert resp.status_code == 201, resp.text
    return uuid.UUID(resp.json()["id"])


# ================================================================== conversations, runs, evals


def test_conversations_are_purged_after_ninety_days_without_activity(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer, fake: FakeProvider
) -> None:
    from tests.integration.test_rag_api import answer

    pg = migrated_postgres
    ready(org, "## Depot\n\nThe depot closes on Fridays.\n")
    old, recent, deleted_old = _conversation(org), _conversation(org), _conversation(org)
    fake._script = [answer("Fridays [S1].")]
    turn = org.post(
        f"/v1/conversations/{old}/messages",
        "member",
        json={"question": "When does the depot close?"},
    )
    assert turn.status_code == 200, turn.text
    assert org.delete(f"/v1/conversations/{deleted_old}", "member").status_code == 204
    _ago(pg, "conversations", "updated_at", old, 90.01)
    _ago(pg, "conversations", "updated_at", deleted_old, 90.01)
    _ago(pg, "conversations", "updated_at", recent, 89.9)
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.conversations == 2
    assert report.errors == []
    left = {
        r["id"] for r in sql(pg, "SELECT id FROM conversations WHERE tenant_id = $1", org.tenant_id)
    }
    assert left == {recent}
    assert (
        sql(pg, "SELECT count(*) AS n FROM conversation_messages WHERE conversation_id = $1", old)[
            0
        ]["n"]
        == 0
    )
    logged = purge_log(pg, org.tenant_id, "conversation")
    assert {r["record_id"] for r in logged} == {old, deleted_old}
    assert all(r["policy_days"] == 90 and r["reason"] == "retention_expired" for r in logged)
    assert next(r for r in logged if r["record_id"] == old)["details"] == {"messages": 2}
    assert org.get(f"/v1/conversations/{old}", "member").status_code == 404


def test_finished_agent_runs_are_purged_after_ninety_days_with_their_details(
    client: Any,
    org: Org,
    migrated_postgres: PostgresInfo,
    s3: S3Info,
    qdrant: QdrantServer,
    mcp: Any,
    held: list[uuid.UUID],
) -> None:
    pg = migrated_postgres
    old_run, old_approval = paused_run(client, org, mcp)
    assert org.post(f"/v1/agent-runs/{old_run}/cancel", "member").status_code == 200
    queued = start(org, make_agent(org)["id"], "Hello").json()["id"]  # unfinished: never purged
    _ago(pg, "agent_runs", "finished_at", uuid.UUID(old_run), 90.01)
    sql(
        pg,
        "UPDATE agent_runs SET created_at = clock_timestamp() - interval '200 days' WHERE id = $1",
        uuid.UUID(queued),
        replica=True,
    )
    assert (
        sql(pg, "SELECT count(*) AS n FROM agent_run_events WHERE run_id = $1", uuid.UUID(old_run))[
            0
        ]["n"]
        > 0
    )
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.agent_runs == 1
    assert report.errors == []
    for table, column in (
        ("agent_runs", "id"),
        ("agent_run_events", "run_id"),
        ("approval_requests", "run_id"),
    ):
        assert (
            sql(pg, f"SELECT count(*) AS n FROM {table} WHERE {column} = $1", uuid.UUID(old_run))[
                0
            ]["n"]
            == 0
        ), table
    assert sql(pg, "SELECT status FROM agent_runs WHERE id = $1", uuid.UUID(queued))[0]["status"]
    # The audit trail keeps the ids (accountability), not the run's content.
    audit = sql(
        pg,
        "SELECT action FROM audit_log WHERE tenant_id = $1 AND resource_id = $2",
        org.tenant_id,
        old_run,
    )
    assert "agent.run_cancelled" in {a["action"] for a in audit}
    (logged,) = purge_log(pg, org.tenant_id, "agent_run")
    assert logged["record_id"] == uuid.UUID(old_run)
    assert logged["details"]["approvals"] == 1
    assert old_approval  # the approval row went with the run


def _seed_eval(pg: PostgresInfo, org: Org, answers: list[tuple[str, float]]) -> list[uuid.UUID]:
    """A finished evaluation run whose results were written ``days`` ago."""
    dataset, run = uuid.uuid4(), uuid.uuid4()
    user = org["admin"].user_id
    sql(
        pg,
        "INSERT INTO eval_datasets (id, tenant_id, name, case_count, created_by) "
        "VALUES ($1, $2, $3, $4, $5)",
        dataset,
        org.tenant_id,
        f"ds-{run.hex[:6]}",
        len(answers),
        user,
        replica=True,
    )
    sql(
        pg,
        "INSERT INTO eval_runs (id, tenant_id, dataset_id, model_alias, status, summary, "
        "created_by, finished_at) VALUES ($1, $2, $3, 'echo', 'succeeded', '{\"passed\": 1}', "
        "$4, clock_timestamp())",
        run,
        org.tenant_id,
        dataset,
        user,
        replica=True,
    )
    results = []
    for position, (text, days) in enumerate(answers, start=1):
        case, result = uuid.uuid4(), uuid.uuid4()
        sql(
            pg,
            "INSERT INTO eval_cases (id, tenant_id, dataset_id, position, question) "
            "VALUES ($1, $2, $3, $4, 'Q?')",
            case,
            org.tenant_id,
            dataset,
            position,
            replica=True,
        )
        sql(
            pg,
            "INSERT INTO eval_results (id, tenant_id, run_id, case_id, answer_status, answer, "
            "passed, latency_ms, created_at) VALUES ($1, $2, $3, $4, 'answered', $5, true, 10, "
            "clock_timestamp() - make_interval(secs => $6))",
            result,
            org.tenant_id,
            run,
            case,
            text,
            days * 86400,
            replica=True,
        )
        results.append(result)
    return results


def test_evaluation_answers_are_redacted_after_thirty_days_and_scores_stay(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    old, recent = _seed_eval(pg, org, [("The secret answer", 30.01), ("A recent answer", 29.9)])
    report = sweep(pg, s3, qdrant, tenant=org.tenant_id)
    assert report.eval_answers == 1
    assert report.errors == []
    rows = {
        r["id"]: r
        for r in sql(
            pg,
            "SELECT id, answer, answer_redacted_at, passed, "
            "answer_status FROM eval_results WHERE id = ANY($1)",
            [old, recent],
        )
    }
    assert rows[old]["answer"] is None
    assert rows[old]["answer_redacted_at"] is not None
    assert rows[old]["passed"] is True
    assert rows[old]["answer_status"] == "answered"
    assert rows[recent]["answer"] == "A recent answer"
    (logged,) = purge_log(pg, org.tenant_id, "eval_answers")
    assert logged["details"] == {"answers": 1}
    assert logged["policy_days"] == 30
    # The redaction is the only change retention may make; nobody else may change a result.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        sql(pg, "UPDATE eval_results SET passed = false WHERE id = $1", recent)


# ================================================================== audit


def test_audit_rows_are_kept_365_days_and_failed_sign_in_emails_are_pseudonymised(
    client: Any, org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    old, recent = uuid.uuid4(), uuid.uuid4()
    for row_id, days in ((old, 365.01), (recent, 364.9)):
        sql(
            pg,
            "INSERT INTO audit_log (id, tenant_id, created_at, actor_type, action, outcome) "
            "VALUES ($1, $2, clock_timestamp() - make_interval(secs => $3), 'system', "
            "'test.event', 'success')",
            row_id,
            org.tenant_id,
            days * 86400,
        )
    # A failed sign-in now: no plaintext address in the audit row.
    email = f"Nobody-{uuid.uuid4().hex[:6]}@Example.org"
    resp = client.post("/v1/auth/login", json={"email": email, "password": "wrong-password-1"})
    assert resp.status_code == 401
    (fresh,) = sql(
        pg,
        "SELECT details FROM audit_log WHERE action = 'auth.login.failed' "
        "AND details->>'email_hash' = $1",
        email_pseudonym(email, _csrf(client)),
    )
    details = json.loads(fresh["details"])
    # Closure A.6: the keyed fingerprint and the reason only (no address, no domain).
    assert details == {"email_hash": email_pseudonym(email, _csrf(client)),
                       "reason": "invalid_credentials"}  # fmt: skip
    # A row written before 0028 still holds the address, and one written by the first 4.1 build
    # holds a domain: the sweep leaves only the fingerprint in both.
    domain_only = uuid.uuid4()
    sql(
        pg,
        "INSERT INTO audit_log (id, actor_type, action, outcome, details) VALUES "
        "($1, 'anonymous', 'auth.login.failed', 'failure', $2::jsonb)",
        domain_only,
        json.dumps({"email_hash": "a" * 64, "email_domain": "example.org", "reason": "x"}),
    )
    # A row written before 0028 still holds the address: the sweep pseudonymises it.
    legacy = uuid.uuid4()
    sql(
        pg,
        "INSERT INTO audit_log (id, actor_type, action, outcome, details) VALUES "
        "($1, 'anonymous', 'auth.login.failed', 'failure', $2::jsonb)",
        legacy,
        json.dumps({"email": email.lower(), "reason": "invalid_credentials"}),
    )
    report = sweep(pg, s3, qdrant)
    assert report.failed_login_emails >= 1
    left = {r["id"] for r in sql(pg, "SELECT id FROM audit_log WHERE id = ANY($1)", [old, recent])}
    assert left == {recent}
    (row,) = sql(pg, "SELECT details FROM audit_log WHERE id = $1", legacy)
    assert json.loads(row["details"]) == {
        "email_hash": email_pseudonym(email, _csrf(client)),
        "reason": "invalid_credentials",
    }
    (row,) = sql(pg, "SELECT details FROM audit_log WHERE id = $1", domain_only)
    assert json.loads(row["details"]) == {"email_hash": "a" * 64, "reason": "x"}
    assert purge_log(pg, org.tenant_id, "audit")[0]["details"]["rows"] >= 1
    # Every other change to an audit row is still refused, for every role.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        sql(pg, "UPDATE audit_log SET details = '{}' WHERE id = $1", recent)


def _csrf(client: Any) -> str:
    secret: str = client.app.state.identity.settings.csrf_secret.get_secret_value()
    return secret


# ================================================================== settings and API keys


def test_only_owners_change_retention_and_only_within_the_limits(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    body = org.get("/v1/retention", "viewer").json()
    assert body["effective"] == {
        "deleted_document_grace_days": 7,
        "conversation_days": 90,
        "agent_run_days": 90,
        "eval_answer_days": 30,
        "audit_days": 365,
    }
    assert body["can_edit"] is False
    assert body["platform"]["backup_retention_days"] == 30
    for who in ("admin", "member"):
        resp = org.client.put("/v1/retention", headers=org._h(who), json={"conversation_days": 30})
        assert resp.status_code == 403, (who, resp.text)
    for bad in (
        {"audit_days": 364},
        {"deleted_document_grace_days": 0},
        {"conversation_days": 9999},
        {"legal_hold": False},
        {"conversation_days": 30.5},
    ):
        resp = org.client.put("/v1/retention", headers=org._h("owner"), json=bad)
        assert resp.status_code == 422, (bad, resp.text)
    ok = org.client.put(
        "/v1/retention",
        headers=org._h("owner"),
        json={"deleted_document_grace_days": 10, "conversation_days": 30},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["effective"]["deleted_document_grace_days"] == 10
    audit = org.get("/v1/audit-log", "owner", params={"action": "retention.settings_updated"})
    (event,) = audit.json()["items"]
    assert event["details"]["conversation_days"] == {"from": None, "to": 30}
    # The new grace period applies to the next deletion.
    doc = ready(org, "## Note\n\nTen days.\n")
    assert org.delete(f"/v1/documents/{doc}", "member").status_code == 204
    (row,) = sql(
        migrated_postgres,
        "SELECT grace_days, eligible_at - deleted_at AS grace FROM "
        "retention_document_purges WHERE document_id = $1",
        uuid.UUID(doc),
    )
    assert row["grace_days"] == 10
    assert row["grace"] == timedelta(days=10)
    # The database enforces both rules itself (RLS: owners only; CHECK: the limits).
    with pytest.raises(asyncpg.CheckViolationError):
        sql(
            migrated_postgres,
            "UPDATE tenant_retention_settings SET audit_days = 30 WHERE tenant_id = $1",
            org.tenant_id,
        )
    asyncio.run(_member_write_refused(migrated_postgres, org))


async def _member_write_refused(pg: PostgresInfo, org: Org) -> None:
    from tests.integration.gateway_support import app_connection, set_ctx

    async with app_connection(pg) as conn:
        for who in ("admin", "member"):
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id, org[who].user_id)
                result = await conn.execute(
                    "UPDATE tenant_retention_settings SET conversation_days = 7, updated_by = $1",
                    org[who].user_id,
                )
                assert result == "UPDATE 0", who  # RLS: not an owner, no row visible to update


def test_api_keys_expire_after_ninety_days_by_default(org: Org) -> None:
    resp = org.post("/v1/api-keys", "owner", json={"name": "ci", "role": "member"})
    assert resp.status_code == 201, resp.text
    expires = datetime.fromisoformat(resp.json()["api_key"]["expires_at"])
    assert abs(expires - (datetime.now(UTC) + timedelta(days=90))) < timedelta(minutes=5)
    explicit = (datetime.now(UTC) + timedelta(days=7)).isoformat()
    resp = org.post(
        "/v1/api-keys", "owner", json={"name": "short", "role": "member", "expires_at": explicit}
    )
    assert resp.status_code == 201
    chosen = datetime.fromisoformat(resp.json()["api_key"]["expires_at"])
    assert abs(chosen - datetime.fromisoformat(explicit)) < timedelta(seconds=1)


# ================================================================== member removal and erasure


def test_removing_a_member_cancels_their_runs_and_no_approval_can_resume_them(
    client: Any,
    org: Org,
    migrated_postgres: PostgresInfo,
    mcp: Any,
    held: list[uuid.UUID],
) -> None:
    pg = migrated_postgres
    paused, approval = paused_run(client, org, mcp, who="member")
    queued = start(org, make_agent(org)["id"], "Hello", "member").json()["id"]
    resp = org.delete(f"/v1/members/{org['member'].membership_id}", "owner")
    assert resp.status_code == 204, resp.text
    runs = {
        str(r["id"]): r["status"]
        for r in sql(
            pg,
            "SELECT id, status FROM agent_runs WHERE id = ANY($1)",
            [uuid.UUID(paused), uuid.UUID(queued)],
        )
    }
    assert runs == {paused: "cancelled", queued: "cancelled"}
    (row,) = sql(
        pg, "SELECT status, arguments FROM approval_requests WHERE id = $1", uuid.UUID(approval)
    )
    assert row["status"] == "cancelled"
    assert row["arguments"] is None
    assert org.post(f"/v1/approvals/{approval}/approve", "approver", json={}).status_code in (
        404,
        409,
    )
    finished = sql(
        pg,
        "SELECT payload FROM agent_run_events WHERE run_id = $1 AND type = 'finished'",
        uuid.UUID(paused),
    )
    assert json.loads(finished[-1]["payload"])["reason"] == "creator_removed"
    (removed,) = org.get("/v1/audit-log", "owner", params={"action": "member.removed"}).json()[
        "items"
    ]
    assert removed["details"]["cancelled_run_count"] == 2
    assert "revoked_key_count" in removed["details"]
    # Their session no longer works.
    assert org.get("/v1/agent-runs", "member").status_code == 401


def test_the_runner_never_starts_a_run_whose_creator_was_removed(
    client: Any, org: Org, migrated_postgres: PostgresInfo, held: list[uuid.UUID]
) -> None:
    """Defence in depth: a task already in flight when the membership ended."""
    run = start(org, make_agent(org)["id"], "Hello", "developer").json()["id"]
    sql(
        migrated_postgres,
        "UPDATE memberships SET status = 'revoked' WHERE id = $1",
        org["developer"].membership_id,
        replica=True,
    )
    result = run_directly(client, org, run, FakeProvider([]))
    assert result == {"status": "cancelled", "reason": "creator_removed"}
    assert (
        sql(migrated_postgres, "SELECT status FROM agent_runs WHERE id = $1", uuid.UUID(run))[0][
            "status"
        ]
        == "cancelled"
    )


def _erase(pg: PostgresInfo, s3: S3Info, qdrant: QdrantServer, user: uuid.UUID) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        async with purge_env(pg, s3, qdrant) as env:
            return await UserEraser(env.db, ledger=env.ledger, process=PROCESS).erase(user)

    return asyncio.run(go())


def test_erasure_pseudonymises_the_user_and_keeps_the_audit_trail(
    org: Org, migrated_postgres: PostgresInfo, s3: S3Info, qdrant: QdrantServer
) -> None:
    pg = migrated_postgres
    member = org["member"]
    conversation = _conversation(org)
    with pytest.raises(ErasureRefusedError, match="active_membership"):
        _erase(pg, s3, qdrant, member.user_id)
    assert org.delete(f"/v1/members/{member.membership_id}", "owner").status_code == 204
    # A legal hold on the person wins.
    from tests.integration.test_retention import _hold, _release

    hold = _hold(pg, org.tenant_id, "user", user=member.user_id)
    with pytest.raises(ErasureRefusedError, match="legal_hold"):
        _erase(pg, s3, qdrant, member.user_id)
    assert sql(pg, "SELECT 1 FROM conversations WHERE id = $1", conversation)  # nothing deleted
    _release(pg, hold)
    out = _erase(pg, s3, qdrant, member.user_id)
    assert out["status"] == "pseudonymised"
    assert out["conversations_purged"] == {str(org.tenant_id): 1}
    (user,) = sql(
        pg,
        "SELECT email, full_name, password_hash, status FROM users WHERE id = $1",
        member.user_id,
    )
    assert user == {
        "email": f"erased-{member.user_id}@erased.invalid",
        "full_name": "",
        "password_hash": None,
        "status": "disabled",
    }
    # Records others depend on still resolve to the (now anonymous) id.
    actors = sql(pg, "SELECT count(*) AS n FROM audit_log WHERE actor_id = $1", member.user_id)
    assert actors[0]["n"] > 0
    assert sql(pg, "SELECT 1 FROM conversations WHERE id = $1", conversation) == []
    assert _erase(pg, s3, qdrant, member.user_id)["status"] == "already_erased"
    # The person can't sign in any more.
    assert (
        org.client.post(
            "/v1/auth/login", json={"email": member.email, "password": "x" * 12}
        ).status_code
        == 401
    )


# ================================================================== the migration itself


def test_migration_0028_upgrades_downgrades_safely_and_refuses_to_drop_purge_records() -> None:
    """A separate disposable PostgreSQL: head -> 0027 refused while purge records exist -> allowed
    explicitly -> the 0027 guards are back exactly -> head again."""
    pw = secrets.token_urlsafe(16)
    with PostgresContainer(
        integration_conftest.POSTGRES_IMAGE,
        username="postgres",
        password=pw,
        dbname="nexus",
        driver=None,
    ) as ct:
        info = PostgresInfo(
            ct.get_container_host_ip(),
            int(ct.get_exposed_port(5432)),
            "nexus",
            pw,
            secrets.token_urlsafe(16),
            secrets.token_urlsafe(16),
            secrets.token_urlsafe(24),
        )
        asyncio.run(run_bootstrap(info))
        cfg = alembic_config(info.owner_url)
        command.upgrade(cfg, "head")
        assert sql(info, "SELECT version_num FROM alembic_version")[0]["version_num"] == "0029"
        sql(
            info,
            "INSERT INTO retention_purge_log (id, data_class, reason, process) VALUES "
            "(gen_random_uuid(), 'user', 'user_erasure', 'test')",
        )
        with pytest.raises(Exception, match="refusing to downgrade 0028"):
            command.downgrade(cfg, "0027")
        # 0029 went down in its own transaction; 0028 refused.
        assert sql(info, "SELECT version_num FROM alembic_version")[0]["version_num"] == "0028"
        sql(info, "ALTER DATABASE nexus SET nexus.retention_downgrade = 'allow'")
        command.downgrade(cfg, "0027")
        sql(info, "ALTER DATABASE nexus RESET nexus.retention_downgrade")
        state = sql(
            info,
            """
            SELECT
              (SELECT count(*) FROM pg_proc WHERE proname LIKE 'nexus_retention%') AS functions,
              (SELECT count(*) FROM pg_class WHERE relname IN ('legal_holds', 'retention_purge_log',
                 'retention_document_purges', 'tenant_retention_settings')) AS tables,
              (SELECT count(*) FROM information_schema.columns
                 WHERE table_name = 'documents' AND column_name = 'purged_at') AS purged_column,
              (SELECT pg_get_triggerdef(oid) FROM pg_trigger
                 WHERE tgname = 'trg_document_chunks_immutable') AS chunks_trigger,
              (SELECT p.proname FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
                 WHERE t.tgname = 'trg_audit_log_no_update_delete') AS audit_function,
              (SELECT position('nexus_retention' in prosrc) FROM pg_proc
                 WHERE proname = 'nexus_document_soft_delete') AS soft_delete_mentions
        """,
        )[0]
        assert state["functions"] == 0
        assert state["tables"] == 0
        assert state["purged_column"] == 0
        assert "BEFORE DELETE OR UPDATE" in state["chunks_trigger"]
        assert state["audit_function"] == "nexus_audit_log_append_only"
        assert state["soft_delete_mentions"] == 0
        command.upgrade(cfg, "head")
        assert sql(info, "SELECT version_num FROM alembic_version")[0]["version_num"] == "0029"
