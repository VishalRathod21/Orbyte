"""Trust matrix T18: only an owner approves a quarantined document (migration 0018).

Three layers are exercised against real PostgreSQL (``nexus_app``, forced RLS): the route
permission (members, viewers and API keys never reach the service), the service rule (an admin is
refused with 403 and an audit record, and nothing changes), and the guard function (a direct
``UPDATE`` in an admin's context is refused even though it bypasses the service entirely).
"""

# ruff: noqa: F811 - pytest fixtures imported from the shared trust test module
from __future__ import annotations

import json
import uuid
from typing import Any

import asyncpg
import pytest

from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import app_connection, audit_rows, set_ctx, superuser
from tests.integration.mgmt_support import Org, key_headers
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401 - shared fixture
from tests.integration.test_documents_trust import (  # noqa: F401 - shared fixtures
    INJECTED,
    PLAN,
    _gc,
    cited_documents,
    client,
    org,
    other,
    ready,
    refused,
    review,
    trust,
    trust_row,
)
from tests.integration.test_rag_api import infra, models_file, upstream  # noqa: F401

REVIEW_SQL = (
    "UPDATE document_trust SET trust_level = $2, reviewed_by_type = 'user', "
    "reviewed_by_user_id = nexus_ctx_user(), reviewed_at = now() WHERE document_id = $1"
)
QUESTION = "What is the meal allowance for the launch trip?"


def quarantined(org: Org, content: str = INJECTED) -> str:
    document_id = ready(org, content, name="travel.md")
    assert review(org, document_id, "quarantine").status_code == 200  # an admin may quarantine
    return document_id


def details(row: asyncpg.Record) -> dict[str, Any]:
    value = row["details"]
    return json.loads(value) if isinstance(value, str) else dict(value)


# ================================================================== API and service


async def test_an_admin_cannot_approve_a_quarantined_document(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    document_id = quarantined(org)
    before = await trust_row(migrated_postgres, org.tenant_id, document_id)

    resp = review(org, document_id, "approve", who="admin")

    assert resp.status_code == 403, resp.text
    assert resp.json()["code"] == "owner_approval_required"
    # Nothing changed: still quarantined, still excluded from retrieval, same review stamp.
    after = await trust_row(migrated_postgres, org.tenant_id, document_id)
    assert after == before
    assert after is not None
    assert after["trust_level"] == "quarantined"
    assert document_id not in cited_documents(org, QUESTION)
    async with superuser(migrated_postgres) as su:
        denied = await audit_rows(su, "document.trust_change_denied", document_id)
        changed = await audit_rows(su, "document.trust_changed", document_id)
    assert [(r["outcome"], r["actor_id"], details(r)) for r in denied] == [
        (
            "denied",
            org["admin"].user_id,
            {
                "previous": "quarantined",
                "requested": "approved",
                "decision": "approve",
                "reason": "owner_required",
            },
        )
    ]
    # The only state change on record is the quarantine itself.
    assert [details(r)["new"] for r in changed] == ["quarantined"]


async def test_an_owner_approves_a_quarantined_document(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    document_id = quarantined(org)
    assert review(org, document_id, "approve", who="admin").status_code == 403

    resp = review(org, document_id, "approve", who="owner")

    assert resp.status_code == 200, resp.text
    assert resp.json()["trust"]["level"] == "approved"
    row = await trust_row(migrated_postgres, org.tenant_id, document_id)
    assert row is not None
    assert (row["trust_level"], row["reviewed_by_user_id"]) == ("approved", org["owner"].user_id)
    assert cited_documents(org, QUESTION)[document_id] == "approved"
    async with superuser(migrated_postgres) as su:
        changed = await audit_rows(su, "document.trust_changed", document_id)
    assert [(details(r)["previous"], details(r)["new"], r["actor_id"]) for r in changed] == [
        ("flagged", "quarantined", org["admin"].user_id),
        ("quarantined", "approved", org["owner"].user_id),
    ]


def test_members_viewers_and_api_keys_never_reach_the_decision(org: Org) -> None:
    document_id = quarantined(org)
    for who in ("member", "viewer"):
        assert review(org, document_id, "approve", who=who).status_code == 403
    for role in ("developer", "member", "viewer"):
        key = key_headers(org.api_key(role, name=f"ci-{role}")["secret"])
        assert review(org, document_id, "approve", who=key).status_code == 403
    assert trust(org, document_id)["level"] == "quarantined"  # type: ignore[index]


def test_every_other_review_stays_open_to_admins(org: Org) -> None:
    """T14-T17: the new rule touches the quarantined -> approved decision only."""
    flagged = ready(org, INJECTED, name="travel.md")
    assert review(org, flagged, "approve", who="admin").status_code == 200  # T14
    assert review(org, flagged, "quarantine", who="admin").status_code == 200  # T17
    clean = ready(org, PLAN)
    assert review(org, clean, "quarantine", who="admin").status_code == 200  # T16
    # ... and a second owner-only refusal changes nothing for the first document.
    assert review(org, flagged, "approve", who="admin").status_code == 403
    assert review(org, clean, "approve", who="owner").status_code == 200


def test_an_owner_of_another_workspace_cannot_approve(org: Org, other: Org) -> None:
    document_id = quarantined(org)
    assert review(other, document_id, "approve", who="owner").status_code == 404
    assert trust(org, document_id)["level"] == "quarantined"  # type: ignore[index]


def test_a_demoted_owner_loses_the_decision_immediately(org: Org) -> None:
    """A role change ends the member's sessions (M1), so a former owner's token is useless."""
    document_id = quarantined(org)
    second = org.join("owner", label="second-owner")
    assert second.role == "owner"
    demoted = org.patch(f"/v1/members/{second.membership_id}", "owner", json={"role": "admin"})
    assert demoted.status_code == 200, demoted.text

    resp = review(org, document_id, "approve", who="second-owner")

    assert resp.status_code == 401, resp.text
    assert trust(org, document_id)["level"] == "quarantined"  # type: ignore[index]
    # The database rule for the same person, now an admin, is covered below.


# ================================================================== database


async def test_the_database_refuses_an_admin_even_without_the_service(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    document_id = uuid.UUID(quarantined(org))
    async with app_connection(migrated_postgres) as conn:
        for who in ("admin", "member", "viewer"):
            await refused(
                conn, (org.tenant_id, org[who].user_id), REVIEW_SQL, document_id, "approved",
                match="only an owner approves a quarantined document",
            )  # fmt: skip
        # A user who is no member of this workspace at all (an id that exists nowhere).
        await refused(
            conn, (org.tenant_id, uuid.uuid4()), REVIEW_SQL, document_id, "approved",
            match="only an owner approves a quarantined document",
        )  # fmt: skip
        # A task context (no user) can never approve anything.
        with pytest.raises(asyncpg.PostgresError):  # noqa: PT012 - one transaction
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id, None)
                await conn.execute(REVIEW_SQL, document_id, "approved")
    row = await trust_row(migrated_postgres, org.tenant_id, str(document_id))
    assert row is not None
    assert row["trust_level"] == "quarantined"

    # The owner's own context is accepted, stamped by the database.
    async with app_connection(migrated_postgres) as conn, conn.transaction():
        await set_ctx(conn, org.tenant_id, org["owner"].user_id)
        assert await conn.execute(REVIEW_SQL, document_id, "approved") == "UPDATE 1"
    row = await trust_row(migrated_postgres, org.tenant_id, str(document_id))
    assert row is not None
    assert (row["trust_level"], row["reviewed_by_user_id"]) == ("approved", org["owner"].user_id)


async def test_the_database_ignores_owners_of_other_workspaces_and_revoked_owners(
    org: Org, other: Org, migrated_postgres: PostgresInfo
) -> None:
    document_id = uuid.UUID(quarantined(org))
    async with app_connection(migrated_postgres) as conn:
        # An owner of another workspace, acting in this workspace's context: not an owner here.
        await refused(
            conn, (org.tenant_id, other["owner"].user_id), REVIEW_SQL, document_id, "approved",
            match="only an owner approves a quarantined document",
        )  # fmt: skip
        # In their own workspace's context the row is invisible (RLS): nothing is updated.
        async with conn.transaction():
            await set_ctx(conn, other.tenant_id, other["owner"].user_id)
            assert await conn.execute(REVIEW_SQL, document_id, "approved") == "UPDATE 0"
    # An owner whose membership was revoked no longer counts.
    second = org.join("owner", label="second-owner")
    assert org.delete(f"/v1/members/{second.membership_id}", "owner").status_code == 204
    async with app_connection(migrated_postgres) as conn:
        await refused(
            conn, (org.tenant_id, second.user_id), REVIEW_SQL, document_id, "approved",
            match="only an owner approves a quarantined document",
        )  # fmt: skip
    row = await trust_row(migrated_postgres, org.tenant_id, str(document_id))
    assert row is not None
    assert row["trust_level"] == "quarantined"


async def test_the_guard_keeps_every_other_rule(org: Org, migrated_postgres: PostgresInfo) -> None:
    """0018 adds one clause; the 0017 rules around it still hold for an admin."""
    flagged = uuid.UUID(ready(org, INJECTED, name="travel.md"))
    clean = uuid.UUID(ready(org, PLAN))
    admin = (org.tenant_id, org["admin"].user_id)
    async with app_connection(migrated_postgres) as conn:
        await refused(conn, admin, REVIEW_SQL, clean, "approved", match="invalid trust transition")
        await refused(conn, admin, REVIEW_SQL, flagged, "clean", match="check constraint|invalid")
        await refused(
            conn, admin,
            "UPDATE document_trust SET instruction_findings = 0 WHERE document_id = $1",
            flagged, match="permission denied",
        )  # fmt: skip
        async with conn.transaction():  # T14 and T17 as an admin, straight in the database
            await set_ctx(conn, *admin)
            assert await conn.execute(REVIEW_SQL, flagged, "approved") == "UPDATE 1"
            assert await conn.execute(REVIEW_SQL, flagged, "quarantined") == "UPDATE 1"
