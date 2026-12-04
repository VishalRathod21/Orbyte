"""G3.5 A3/A2: re-screening and the approved trust policy end to end (migration 0017, ADR-0039).

Real PostgreSQL (``nexus_app``, forced RLS), RabbitMQ, Qdrant and the in-process worker (fake
embedder). A "newer screening version" is simulated by patching, in this process only, the
version the re-screen uses and adding one extra rule (a chunk containing ``zebra-protocol`` is a
finding), so the policy's outcomes can be produced deliberately. The database guard is exercised
directly as ``nexus_app`` in a task context (no user) and in a user context.
"""

from __future__ import annotations

import asyncio
import gc
import json
import time
import uuid
from collections.abc import Iterable, Iterator
from typing import Any

import asyncpg
import pytest
from fastapi.testclient import TestClient

import nexus.modules.documents.rescreen as rescreen_module
import nexus.tasks.documents as document_tasks
from nexus.modules.documents.screening import DocumentScreening, screen_document
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import superuser
from tests.integration.mgmt_support import Org, key_headers, new_org
from tests.integration.test_documents_ingestion import (  # noqa: F401 - shared fixtures
    client,
    infra,
    tenant_conn,
    upload,
    wait_for_status,
    worker_app,
)
from tests.integration.test_documents_trust import INJECTED, PLAN

NEWER = "screen-test-9"
ZEBRA = "\n\n## Protocol\n\nThe zebra-protocol checklist is kept by the depot supervisor.\n"


@pytest.fixture(autouse=True)
def _gc() -> Iterator[None]:
    yield
    gc.collect()


@pytest.fixture
def org(client: TestClient) -> Org:  # noqa: F811
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


@pytest.fixture
def newer_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the current rules are a newer version with one more rule (this process only)."""

    def newer(text: str, chunks: Iterable[str]) -> DocumentScreening:
        chunks = list(chunks)
        if "explode-marker" in text:
            raise ValueError("simulated screening failure")
        base = screen_document(text, chunks)
        extra = [i for i, c in enumerate(chunks) if "zebra-protocol" in c]
        indexes = tuple(sorted(set(base.flagged_chunk_indexes) | set(extra)))
        return DocumentScreening(
            base.instruction_findings + len(extra), len(indexes), base.superseded,
            version=NEWER, flagged_chunk_indexes=indexes,
        )  # fmt: skip

    monkeypatch.setattr(rescreen_module, "screen_document", newer)
    monkeypatch.setattr(rescreen_module, "SCREENING_VERSION", NEWER)
    monkeypatch.setattr(document_tasks, "SCREENING_VERSION", NEWER)


# ================================================================== helpers


def ready(org: Org, content: str, name: str) -> str:
    document_id = upload(org, "member", content=content, name=name)
    wait_for_status(org, document_id, "ready")
    return document_id


def trust(org: Org, document_id: str) -> dict[str, Any]:
    resp = org.get(f"/v1/documents/{document_id}", "viewer")
    assert resp.status_code == 200, resp.text
    value: dict[str, Any] = resp.json()["trust"]
    return value


def review(org: Org, document_id: str, decision: str, who: str = "admin") -> Any:
    return org.post(f"/v1/documents/{document_id}/trust", who, json={"decision": decision})


async def history(pg: PostgresInfo, tenant: uuid.UUID, document_id: str) -> list[dict[str, Any]]:
    async with tenant_conn(pg, tenant) as conn:
        rows = await conn.fetch(
            "SELECT * FROM document_screening_history WHERE document_id = $1 ORDER BY created_at",
            uuid.UUID(document_id),
        )
    return [dict(r) for r in rows]


async def wait_rescreened(pg: PostgresInfo, tenant: uuid.UUID, count: int) -> None:
    deadline = time.monotonic() + 90
    while True:
        async with tenant_conn(pg, tenant) as conn:
            done = await conn.fetchval(
                "SELECT count(*) FROM document_screening_history WHERE screening_version = $1",
                NEWER,
            )
        if done >= count:
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"re-screen: {done} of {count} documents after 90 s")
        await asyncio.sleep(0.3)


async def events(pg: PostgresInfo, tenant: uuid.UUID, action: str) -> list[dict[str, Any]]:
    async with superuser(pg) as su:
        rows = await su.fetch(
            "SELECT * FROM audit_log WHERE tenant_id = $1 AND action = $2 ORDER BY created_at",
            tenant,
            action,
        )
    out = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("details"), str):
            item["details"] = json.loads(item["details"])
        out.append(item)
    return out


def rescreen(org: Org, who: str = "owner") -> Any:
    return org.post("/v1/documents/rescreen", who)


# ================================================================== the policy end to end


async def test_a_rescreen_applies_the_approved_policy(
    org: Org, migrated_postgres: PostgresInfo, newer_rules: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(document_tasks, "PAGE_SIZE", 2)  # several pages: the chain continues
    pg, tenant = migrated_postgres, org.tenant_id
    clean_new = ready(org, PLAN + ZEBRA, "clean-new.md")  # T06 clean -> flagged
    clean_same = ready(org, PLAN, "clean-same.md")  # T05 stays clean
    flagged = ready(org, INJECTED, "flagged.md")  # T07 stays flagged
    approved_new = ready(org, INJECTED + ZEBRA, "approved-new.md")  # T10 re-review
    approved_same = ready(org, INJECTED.replace("Travel", "Trip"), "approved-same.md")  # T11
    quarantined = ready(org, PLAN.replace("Launch", "Start") + ZEBRA, "quarantined.md")  # T12
    for doc in (approved_new, approved_same):
        assert review(org, doc, "approve").status_code == 200
    assert review(org, quarantined, "quarantine").status_code == 200
    before = {d: trust(org, d) for d in (clean_new, clean_same, flagged, approved_new)}
    assert before[clean_new]["level"] == "clean"
    assert before[clean_new]["review_required"] is False

    resp = rescreen(org)
    assert resp.status_code == 202, resp.text
    assert resp.json()["queued"] is True  # (the reported version is the real one)
    await wait_rescreened(pg, tenant, 6)

    expected = {
        clean_new: ("flagged", False), clean_same: ("clean", False), flagged: ("flagged", False),
        approved_new: ("approved", True), approved_same: ("approved", False),
        quarantined: ("quarantined", False),
    }  # fmt: skip
    for doc, (level, required) in expected.items():
        t = trust(org, doc)
        assert (t["level"], t["review_required"]) == (level, required), doc
        rows = await history(pg, tenant, doc)
        # The initial screening plus exactly one re-screen record, never changed.
        assert [r["screened_by"] for r in rows] == ["ingestion", "rescreen"], doc
        assert (rows[-1]["trust_after"], rows[-1]["review_required_after"]) == (level, required)
    # The first screening on the trust row never changes; a stricter outcome is based on its
    # re-screen record (basis_history_id), and only those two rows have one.
    for doc in expected:
        assert trust(org, doc)["screening_version"] != NEWER, doc
        assert trust(org, doc)["screened_by"] == "ingestion", doc
    async with tenant_conn(pg, tenant) as conn:
        based = await conn.fetch(
            "SELECT t.document_id, h.screening_version FROM document_trust t "
            "JOIN document_screening_history h ON h.id = t.basis_history_id"
        )
    assert {str(r["document_id"]): r["screening_version"] for r in based} == {
        clean_new: NEWER, approved_new: NEWER,
    }  # fmt: skip
    # Exactly the two stricter outcomes were audited, as the task, with counts only.
    stricter = await events(pg, tenant, "document.trust_rescreened")
    assert sorted(r["resource_id"] for r in stricter) == sorted([clean_new, approved_new])
    assert {r["actor_type"] for r in stricter} == {"task"}
    assert len(await events(pg, tenant, "documents.rescreen_requested")) == 1

    # T13: repeating the run changes nothing and writes no history.
    assert rescreen(org).status_code == 202
    await asyncio.sleep(3)
    for doc in expected:
        assert len(await history(pg, tenant, doc)) == 2

    # T19: acknowledging the re-review keeps it approved and clears the flag (audited);
    # acknowledging again, or a document without a pending re-review, is refused.
    resp = review(org, approved_new, "acknowledge")
    assert resp.status_code == 200, resp.text
    assert (resp.json()["trust"]["level"], resp.json()["trust"]["review_required"]) == (
        "approved", False,
    )  # fmt: skip
    assert review(org, approved_new, "acknowledge").status_code == 409
    assert review(org, approved_same, "acknowledge").status_code == 409
    assert review(org, clean_same, "acknowledge").status_code == 409
    changes = await events(pg, tenant, "document.trust_changed")
    assert any(r["details"].get("decision") == "acknowledge" for r in changes)


async def test_quarantining_a_document_marked_for_re_review_clears_the_flag(
    org: Org, migrated_postgres: PostgresInfo, newer_rules: None
) -> None:
    doc = ready(org, INJECTED + ZEBRA, "rr.md")
    assert review(org, doc, "approve").status_code == 200
    assert rescreen(org).status_code == 202
    await wait_rescreened(migrated_postgres, org.tenant_id, 1)
    assert trust(org, doc)["review_required"] is True
    resp = review(org, doc, "quarantine")  # T20
    assert resp.status_code == 200, resp.text
    assert (resp.json()["trust"]["level"], resp.json()["trust"]["review_required"]) == (
        "quarantined", False,
    )  # fmt: skip


async def test_one_failing_document_does_not_stop_the_run(
    org: Org, migrated_postgres: PostgresInfo, newer_rules: None
) -> None:
    bad = ready(org, PLAN + "\n\nexplode-marker\n", "bad.md")
    good = ready(org, PLAN + ZEBRA, "good.md")
    assert rescreen(org).status_code == 202
    await wait_rescreened(migrated_postgres, org.tenant_id, 1)
    assert trust(org, good)["level"] == "flagged"
    assert len(await history(migrated_postgres, org.tenant_id, bad)) == 1  # failed: untouched
    assert trust(org, bad)["level"] == "clean"


async def test_deleted_documents_and_other_workspaces_are_never_rescreened(
    org: Org,
    client: TestClient,  # noqa: F811
    migrated_postgres: PostgresInfo,
    newer_rules: None,
) -> None:
    other = new_org(client, with_roles=("owner", "member", "viewer"))
    theirs = ready(other, PLAN + ZEBRA, "theirs.md")
    deleted = ready(org, PLAN + ZEBRA, "deleted.md")
    assert org.delete(f"/v1/documents/{deleted}", "member").status_code == 204
    mine = ready(org, PLAN + ZEBRA, "mine.md")
    assert rescreen(org).status_code == 202
    await wait_rescreened(migrated_postgres, org.tenant_id, 1)
    await asyncio.sleep(2)
    assert trust(org, mine)["level"] == "flagged"
    assert len(await history(migrated_postgres, org.tenant_id, deleted)) == 1  # T25
    assert trust(other, theirs)["level"] == "clean"  # T27: another workspace is untouched
    assert len(await history(migrated_postgres, other.tenant_id, theirs)) == 1


def test_only_owners_and_admins_with_a_session_may_rescreen(org: Org) -> None:
    for who in ("member", "viewer"):
        assert rescreen(org, who).status_code == 403, who
    owner_key = key_headers(org.api_key("member")["secret"])  # keys never hold tenant:update
    resp = org.client.post("/v1/documents/rescreen", headers=owner_key)
    assert resp.status_code in {401, 403}
    assert rescreen(org, "admin").status_code == 202


# ================================================================== the database guard


async def _system(pg: PostgresInfo, tenant: uuid.UUID, sql: str, *args: Any) -> None:
    """One statement as nexus_app in a task context (tenant set, no user)."""
    async with tenant_conn(pg, tenant) as conn:
        await conn.execute(sql, *args)


async def _record(
    pg: PostgresInfo, tenant: uuid.UUID, document_id: uuid.UUID, after: str, required: bool
) -> uuid.UUID:
    """Append a re-screen history record as the system would (task context)."""
    history_id = uuid.uuid4()
    await _system(
        pg, tenant,
        "INSERT INTO document_screening_history (id, tenant_id, document_id, screening_version, "
        "screened_by, instruction_findings, flagged_chunks, superseded, flagged_chunk_indexes, "
        "trust_before, trust_after, review_required_after) VALUES ($1, nexus_ctx_tenant(), $2, "
        "'screen-test-guard', 'rescreen', 1, 1, false, '{0}', NULL, $3, $4)",
        history_id, document_id, after, required,
    )  # fmt: skip
    return history_id


async def test_a_context_without_a_user_can_only_make_trust_stricter(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    pg, tenant = migrated_postgres, org.tenant_id
    clean = uuid.UUID(ready(org, PLAN, "c.md"))
    flagged = uuid.UUID(ready(org, INJECTED, "f.md"))
    approved = uuid.UUID(ready(org, INJECTED.replace("Travel", "Trip"), "a.md"))
    assert review(org, str(approved), "approve").status_code == 200
    refused = (asyncpg.InsufficientPrivilegeError, asyncpg.CheckViolationError)
    as_flagged = await _record(pg, tenant, clean, "flagged", False)
    as_review = await _record(pg, tenant, approved, "approved", True)
    as_clean = await _record(pg, tenant, flagged, "clean", False)
    forbidden = [
        # T23: never an approval; T24: flagged never cleared (even with a matching record)
        ("UPDATE document_trust SET trust_level = 'approved', basis_history_id = $2 "
         "WHERE document_id = $1", flagged, as_review),
        ("UPDATE document_trust SET trust_level = 'clean', basis_history_id = $2 "
         "WHERE document_id = $1", flagged, as_clean),
        # a stricter change must name a new, matching re-screen record of the same document
        ("UPDATE document_trust SET trust_level = 'flagged' WHERE document_id = $1 "
         "AND $2::uuid IS NOT NULL", clean, as_flagged),
        ("UPDATE document_trust SET trust_level = 'flagged', basis_history_id = $2 "
         "WHERE document_id = $1", clean, as_review),
        ("UPDATE document_trust SET trust_level = 'flagged', basis_history_id = $2 "
         "WHERE document_id = $1", flagged, as_flagged),
        # clean -> quarantined is a review decision, not a re-screen outcome
        ("UPDATE document_trust SET trust_level = 'quarantined', basis_history_id = $2 "
         "WHERE document_id = $1", clean, as_flagged),
        # the reviewer columns and the first screening are not the system's to change
        ("UPDATE document_trust SET reviewed_at = now(), review_required = true, "
         "basis_history_id = $2 WHERE document_id = $1", approved, as_review),
        ("UPDATE document_trust SET instruction_findings = 5 WHERE document_id = $1 "
         "AND $2::uuid IS NOT NULL", clean, as_flagged),
    ]  # fmt: skip
    for sql, doc, record in forbidden:
        with pytest.raises(refused):
            await _system(pg, tenant, sql, doc, record)
    # Allowed: clean -> flagged, and marking an approved document for re-review.
    await _system(
        pg, tenant,
        "UPDATE document_trust SET trust_level = 'flagged', basis_history_id = $2 "
        "WHERE document_id = $1", clean, as_flagged,
    )  # fmt: skip
    await _system(
        pg, tenant,
        "UPDATE document_trust SET review_required = true, basis_history_id = $2 "
        "WHERE document_id = $1", approved, as_review,
    )  # fmt: skip
    assert trust(org, str(clean))["level"] == "flagged"
    assert trust(org, str(clean))["instruction_findings"] == 0  # the first screening, unchanged
    assert trust(org, str(approved))["review_required"] is True
    # ...but a system context can't clear the re-review again.
    as_cleared = await _record(pg, tenant, approved, "approved", False)
    with pytest.raises(refused):
        await _system(
            pg, tenant,
            "UPDATE document_trust SET review_required = false, basis_history_id = $2 "
            "WHERE document_id = $1", approved, as_cleared,
        )  # fmt: skip
    # Another tenant's record can never become a basis (composite foreign key).
    other_tenant_record = uuid.uuid4()
    with pytest.raises((asyncpg.ForeignKeyViolationError, *refused)):
        await _system(
            pg, tenant,
            "UPDATE document_trust SET review_required = false, basis_history_id = $2 "
            "WHERE document_id = $1", approved, other_tenant_record,
        )  # fmt: skip


async def test_screening_history_is_append_only_and_tenant_scoped(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    doc = uuid.UUID(ready(org, PLAN, "h.md"))
    rows = await history(migrated_postgres, org.tenant_id, str(doc))
    assert len(rows) == 1
    assert (rows[0]["screened_by"], rows[0]["trust_before"], rows[0]["trust_after"]) == (
        "ingestion", None, "clean",
    )  # fmt: skip
    for sql in (
        "UPDATE document_screening_history SET trust_after = 'approved' WHERE document_id = $1",
        "DELETE FROM document_screening_history WHERE document_id = $1",
        "UPDATE document_judge_verdicts SET judged = 0 WHERE document_id = $1",
        "DELETE FROM document_judge_verdicts WHERE document_id = $1",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _system(migrated_postgres, org.tenant_id, sql, doc)
    async with tenant_conn(migrated_postgres, uuid.uuid4()) as conn:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM document_screening_history WHERE document_id = $1", doc
            )
            == 0
        )
