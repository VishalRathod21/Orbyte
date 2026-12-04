"""G2.1: document upload, listing, metadata and soft deletion, end to end.

Real PostgreSQL (restricted ``nexus_app`` role, forced RLS, migration 0013), the real S3 adapter
against the suite's SeaweedFS, Redis and the app. Nothing here embeds, chunks or retrieves.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from nexus.core.storage import S3ObjectStorage, StorageError
from nexus.modules.documents import repository as documents_repository
from nexus.modules.documents.service import MAX_DOCUMENT_BYTES, storage_key
from tests.integration.auth_support import Infra, audit_actions
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.gateway_support import app_connection, as_role, set_ctx
from tests.integration.mgmt_support import Org, key_headers, new_org, org_client

CONTENT = b"# Quarterly plan\n\nThe launch moves to the ninth of March.\n"
SECRET_LINE = "The launch moves to the ninth of March."
ROLES = ("owner", "developer", "member", "viewer")


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
def client(infra: Infra) -> Iterator[TestClient]:
    with org_client(infra, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=ROLES)


@pytest.fixture
def other(client: TestClient) -> Org:
    """A second, unrelated workspace on the same deployment."""
    return new_org(client, with_roles=("owner",))


@contextmanager
def pg_error(state: str, match: str | None = None) -> Iterator[None]:
    with pytest.raises(asyncpg.PostgresError, match=match) as info:
        yield
    assert info.value.sqlstate == state, info.value


def upload(
    org: Org,
    who: str | dict[str, str],
    filename: str = "plan.md",
    data: Any = CONTENT,
    content_type: str | None = "text/markdown",
) -> httpx.Response:
    headers = dict(org._h(who))
    if content_type is not None:
        headers["Content-Type"] = content_type
    resp: httpx.Response = org.client.post(
        "/v1/documents", params={"filename": filename}, content=data, headers=headers
    )
    return resp


def uploaded(org: Org, who: str | dict[str, str] = "developer", **kw: Any) -> dict[str, Any]:
    resp = upload(org, who, **kw)
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def rows(pg: PostgresInfo, tenant: uuid.UUID) -> list[dict[str, Any]]:
    """Every row of the tenant, deleted ones included, as the runtime role would see them."""
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, tenant)
        found = await conn.fetch("SELECT * FROM documents ORDER BY id")
    return [dict(r) for r in found]


async def stored(infra: Infra, key: str) -> bytes | None:
    async with S3ObjectStorage.from_settings(infra.settings()) as storage:
        if not await storage.exists(key):
            return None
        data: bytes = await storage.get(key)
        return data


# ================================================================== upload


async def test_upload_persists_metadata_and_content(
    org: Org, infra: Infra, migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    resp = upload(org, "developer", "plan.md", CONTENT, "text/markdown; charset=utf-8")
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body == {
        "id": body["id"],
        "filename": "plan.md",
        "content_type": "text/markdown",
        "size_bytes": len(CONTENT),
        "content_sha256": hashlib.sha256(CONTENT).hexdigest(),
        "created_by_type": "user",
        "created_by": str(org["developer"].user_id),
        "created_at": body["created_at"],
        # G2.2: every new document starts with a pending ingestion.
        "ingestion": {
            "status": "pending",
            "attempts": 0,
            "chunk_count": None,
            "error_code": None,
            "updated_at": body["ingestion"]["updated_at"],
        },
        # G2.10: screened when ingestion finishes; nothing yet at upload time.
        "trust": None,
    }
    # Neither the storage location nor the tenant id is part of the API.
    assert "storage_key" not in body
    assert "tenant_id" not in body

    (row,) = await rows(migrated_postgres, org.tenant_id)
    document_id = uuid.UUID(body["id"])
    assert row["id"] == document_id
    assert row["tenant_id"] == org.tenant_id
    assert row["storage_key"] == storage_key(org.tenant_id, document_id)
    assert (row["created_by_type"], row["created_by_user_id"], row["created_by_api_key_id"]) == (
        "user", org["developer"].user_id, None,
    )  # fmt: skip
    assert row["deleted_at"] is None
    assert row["created_at"] is not None
    # The original bytes are in object storage, byte for byte, under the derived key.
    assert await stored(infra, row["storage_key"]) == CONTENT
    assert "plan.md" not in row["storage_key"]

    events = [
        json.loads(r["details"])
        for r in await audit_actions(owner_conn, org.tenant_id)
        if r["action"] == "document.uploaded"
    ]
    assert events == [{"content_type": "text/markdown", "size_bytes": len(CONTENT)}]


async def test_text_upload_and_api_key_upload(org: Org, migrated_postgres: PostgresInfo) -> None:
    text = uploaded(
        org, "member", filename="notes.txt", data=b"plain notes", content_type="text/plain"
    )
    assert (text["content_type"], text["filename"]) == ("text/plain", "notes.txt")
    key = org.api_key("developer")
    by_key = uploaded(org, key_headers(key["secret"]), filename="from-key.md")
    assert (by_key["created_by_type"], by_key["created_by"]) == ("api_key", key["api_key"]["id"])
    found = {r["filename"]: r for r in await rows(migrated_postgres, org.tenant_id)}
    assert str(found["from-key.md"]["created_by_api_key_id"]) == key["api_key"]["id"]
    assert found["from-key.md"]["created_by_user_id"] is None


def test_unicode_filename_and_content_round_trip(org: Org) -> None:
    data = "# नोट्स\n\nपहला अनुच्छेद।\n".encode()
    body = uploaded(org, filename="नोट्स.md", data=data)
    assert body["filename"] == "नोट्स.md"
    assert body["size_bytes"] == len(data)
    assert org.get(f"/v1/documents/{body['id']}", "viewer").json()["filename"] == "नोट्स.md"


# ================================================================== authentication, authorization


async def test_authentication_is_required(org: Org, migrated_postgres: PostgresInfo) -> None:
    some_id = uuid.uuid4()
    anonymous = [
        org.client.post("/v1/documents", params={"filename": "a.txt"}, content=b"x",
                        headers={"Content-Type": "text/plain"}),
        org.client.get("/v1/documents"),
        org.client.get(f"/v1/documents/{some_id}"),
        org.client.delete(f"/v1/documents/{some_id}"),
    ]  # fmt: skip
    assert [r.status_code for r in anonymous] == [401, 401, 401, 401]
    bad_key = key_headers("nx_live_AAAAAAAAAAAA_" + "A" * 43)
    assert upload(org, bad_key).status_code == 401
    assert org.get("/v1/documents", bad_key).status_code == 401
    assert await rows(migrated_postgres, org.tenant_id) == []


async def test_permissions_are_enforced(
    org: Org, owner_conn: asyncpg.Connection, migrated_postgres: PostgresInfo
) -> None:
    document = uploaded(org, "member")
    # viewer holds documents:read but not documents:write, as a session and as an API key.
    viewer_key = key_headers(org.api_key("viewer")["secret"])
    for who in ("viewer", viewer_key):
        assert org.get("/v1/documents", who).status_code == 200
        assert org.get(f"/v1/documents/{document['id']}", who).status_code == 200
        assert upload(org, who).status_code == 403
        assert org.delete(f"/v1/documents/{document['id']}", who).status_code == 403
    for role in ("owner", "developer", "member"):
        assert upload(org, role, filename=f"{role}.md").status_code == 201, role
    denied = [
        json.loads(r["details"])["permission"]
        for r in await audit_actions(owner_conn, org.tenant_id)
        if r["action"] == "authz.denied"
    ]
    assert denied == ["documents:write"] * 4
    # The refused writes changed nothing.
    live = [r for r in await rows(migrated_postgres, org.tenant_id) if r["deleted_at"] is None]
    assert len(live) == 4


# ================================================================== validation


@pytest.mark.parametrize(
    "filename",
    ["../notes.txt", "../../etc/passwd", "a/b.txt", "a\\b.txt", ".hidden.txt", "notes",
     "notes.pdf", "notes.txt.exe", " notes.txt", "no\x00te.txt", "no\nte.txt", "a<b>.txt",
     "x" * 252 + ".txt", "notes.md"],
)  # fmt: skip
async def test_bad_filenames_are_refused_and_nothing_is_stored(
    org: Org, migrated_postgres: PostgresInfo, filename: str
) -> None:
    resp = upload(org, "developer", filename, b"some text", "text/plain")
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "invalid_filename"
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert await rows(migrated_postgres, org.tenant_id) == []


def test_missing_or_oversized_filename_parameter(org: Org) -> None:
    headers = {**org["developer"].headers, "Content-Type": "text/plain"}
    assert org.client.post("/v1/documents", content=b"x", headers=headers).status_code == 422
    resp = org.client.post(
        "/v1/documents", params={"filename": "x" * 2000 + ".txt"}, content=b"x", headers=headers
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "content_type",
    [None, "application/pdf", "application/json", "application/octet-stream", "text/html",
     "multipart/form-data; boundary=x", "text/plain; charset=latin-1", "text/plain; x=y"],
)  # fmt: skip
async def test_unsupported_content_types_are_refused(
    org: Org, migrated_postgres: PostgresInfo, content_type: str | None
) -> None:
    resp = upload(org, "developer", "notes.txt", b"some text", content_type)
    assert (resp.status_code, resp.json()["code"]) == (415, "unsupported_content_type")
    assert await rows(migrated_postgres, org.tenant_id) == []


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"", "empty_document"),
        (b"  \n\t \r\n", "empty_document"),
        (b"caf\xe9", "invalid_content"),
        (b"\xff\xfe\x00h\x00i", "invalid_content"),
        (b"text\x00more", "invalid_content"),
        (b"%PDF-1.7\n\x00\x01\xff", "invalid_content"),
    ],
)
async def test_content_that_is_not_text_is_refused(
    org: Org, migrated_postgres: PostgresInfo, data: bytes, code: str
) -> None:
    resp = upload(org, "developer", "notes.txt", data, "text/plain")
    assert (resp.status_code, resp.json()["code"]) == (422, code)
    assert await rows(migrated_postgres, org.tenant_id) == []


# ================================================================== size limits


async def test_exactly_ten_mebibytes_is_accepted(org: Org, infra: Infra) -> None:
    data = b"a" * MAX_DOCUMENT_BYTES
    body = uploaded(org, filename="big.txt", data=data, content_type="text/plain")
    assert body["size_bytes"] == 10 * 1024 * 1024
    key = storage_key(org.tenant_id, uuid.UUID(body["id"]))
    stored_bytes = await stored(infra, key)
    assert stored_bytes is not None
    assert hashlib.sha256(stored_bytes).hexdigest() == body["content_sha256"]


async def test_one_byte_over_the_limit_is_refused(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    resp = upload(org, "developer", "big.txt", b"a" * (MAX_DOCUMENT_BYTES + 1), "text/plain")
    assert (resp.status_code, resp.json()["code"]) == (413, "document_too_large")
    assert await rows(migrated_postgres, org.tenant_id) == []


async def test_the_limit_holds_without_a_content_length(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    """A chunked body declares no length: the limit is enforced while reading."""
    sent = 0

    def body() -> Iterator[bytes]:
        nonlocal sent
        for _ in range(40):  # up to 40 MiB offered
            sent += 1024 * 1024
            yield b"a" * (1024 * 1024)

    resp = upload(org, "developer", "big.txt", body(), "text/plain")
    assert (resp.status_code, resp.json()["code"]) == (413, "document_too_large")
    assert await rows(migrated_postgres, org.tenant_id) == []


def test_size_is_checked_only_after_authorization(org: Org) -> None:
    big = b"a" * (MAX_DOCUMENT_BYTES + 1)
    headers = {"Content-Type": "text/plain"}
    resp = org.client.post(
        "/v1/documents", params={"filename": "a.txt"}, content=big, headers=headers
    )
    assert resp.status_code == 401
    assert upload(org, "viewer", "a.txt", big, "text/plain").status_code == 403


# ================================================================== list and get


def test_listing_is_newest_first_and_paginated(org: Org) -> None:
    ids = [uploaded(org, filename=f"doc-{i}.md")["id"] for i in range(5)]
    first = org.get("/v1/documents", "viewer", params={"limit": 2}).json()
    assert [d["id"] for d in first["items"]] == [ids[4], ids[3]]
    assert first["next_cursor"]
    second = org.get(
        "/v1/documents", "viewer", params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()
    assert [d["id"] for d in second["items"]] == [ids[2], ids[1]]
    third = org.get(
        "/v1/documents", "viewer", params={"limit": 2, "cursor": second["next_cursor"]}
    ).json()
    assert [d["id"] for d in third["items"]] == [ids[0]]
    assert third["next_cursor"] is None
    everything = org.get("/v1/documents", "viewer").json()
    assert [d["id"] for d in everything["items"]] == ids[::-1]
    assert everything["next_cursor"] is None


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"limit": "x"}, {"cursor": "not-a-cursor"}, {"cursor": ""},
     {"cursor": "W10"}, {"cursor": "x" * 300}],
)  # fmt: skip
def test_bad_listing_parameters(org: Org, params: dict[str, Any]) -> None:
    assert org.get("/v1/documents", "viewer", params=params).status_code == 422


def test_get_metadata(org: Org) -> None:
    document = uploaded(org)
    resp = org.get(f"/v1/documents/{document['id']}", "viewer")
    assert resp.status_code == 200
    assert resp.json() == document
    missing = org.get(f"/v1/documents/{uuid.uuid4()}", "viewer")
    assert (missing.status_code, missing.json()["code"]) == (404, "document_not_found")
    assert org.get("/v1/documents/not-a-uuid", "viewer").status_code == 422


# ================================================================== soft deletion


async def test_soft_delete_hides_the_document_but_keeps_the_record(
    org: Org, infra: Infra, migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    kept, gone = uploaded(org, filename="kept.md"), uploaded(org, filename="gone.md")
    resp = org.delete(f"/v1/documents/{gone['id']}", "member")
    assert resp.status_code == 204
    assert resp.content == b""

    # Normal access no longer finds it, for anyone.
    for who in ("owner", "developer", "member", "viewer"):
        assert org.get(f"/v1/documents/{gone['id']}", who).status_code == 404
    assert [d["id"] for d in org.get("/v1/documents", "viewer").json()["items"]] == [kept["id"]]
    # Deleting again is a 404, not a second deletion.
    again = org.delete(f"/v1/documents/{gone['id']}", "owner")
    assert (again.status_code, again.json()["code"]) == (404, "document_not_found")

    # The record is still there, marked deleted by the member, and so are the bytes.
    by_id = {str(r["id"]): r for r in await rows(migrated_postgres, org.tenant_id)}
    assert set(by_id) == {kept["id"], gone["id"]}
    row = by_id[gone["id"]]
    assert row["deleted_at"] is not None
    assert (row["deleted_by_type"], row["deleted_by_user_id"], row["deleted_by_api_key_id"]) == (
        "user", org["member"].user_id, None,
    )  # fmt: skip
    assert row["filename"] == "gone.md"
    assert by_id[kept["id"]]["deleted_at"] is None
    assert await stored(infra, row["storage_key"]) == CONTENT

    deleted_events = [
        r
        for r in await audit_actions(owner_conn, org.tenant_id)
        if r["action"] == "document.deleted"
    ]
    assert len(deleted_events) == 1  # the refused second delete recorded nothing


async def test_api_key_delete_is_attributed_to_the_key(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    document = uploaded(org)
    key = org.api_key("developer")
    assert (
        org.delete(f"/v1/documents/{document['id']}", key_headers(key["secret"])).status_code == 204
    )
    (row,) = await rows(migrated_postgres, org.tenant_id)
    assert row["deleted_by_type"] == "api_key"
    assert str(row["deleted_by_api_key_id"]) == key["api_key"]["id"]
    assert row["deleted_by_user_id"] is None


def test_delete_of_unknown_or_malformed_ids(org: Org) -> None:
    assert org.delete(f"/v1/documents/{uuid.uuid4()}", "owner").status_code == 404
    assert org.delete("/v1/documents/not-a-uuid", "owner").status_code == 422


# ================================================================== tenant isolation


async def test_another_tenant_cannot_see_or_change_a_document(
    org: Org, other: Org, infra: Infra, migrated_postgres: PostgresInfo
) -> None:
    mine = uploaded(org, filename="mine.md")
    theirs = uploaded(other, "owner", filename="theirs.md")

    # Listing shows only the caller's own documents.
    assert [d["id"] for d in org.get("/v1/documents", "owner").json()["items"]] == [mine["id"]]
    assert [d["id"] for d in other.get("/v1/documents", "owner").json()["items"]] == [theirs["id"]]
    # A foreign id answers exactly like an id that does not exist.
    foreign = other.get(f"/v1/documents/{mine['id']}", "owner")
    unknown = other.get(f"/v1/documents/{uuid.uuid4()}", "owner")
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json() == unknown.json()
    assert other.delete(f"/v1/documents/{mine['id']}", "owner").status_code == 404
    other_key = key_headers(other.api_key("developer")["secret"])
    assert other.get(f"/v1/documents/{mine['id']}", other_key).status_code == 404
    assert other.delete(f"/v1/documents/{mine['id']}", other_key).status_code == 404

    # The owner's document is untouched.
    assert org.get(f"/v1/documents/{mine['id']}", "owner").status_code == 200
    (row,) = await rows(migrated_postgres, org.tenant_id)
    assert row["deleted_at"] is None
    # Each tenant's bytes sit under its own prefix.
    (their_row,) = await rows(migrated_postgres, other.tenant_id)
    assert row["storage_key"].startswith(f"tenants/{org.tenant_id}/")
    assert their_row["storage_key"].startswith(f"tenants/{other.tenant_id}/")
    assert await stored(infra, row["storage_key"]) == CONTENT


async def test_row_level_security_isolates_tenants_in_the_database(
    org: Org, other: Org, migrated_postgres: PostgresInfo
) -> None:
    pg = migrated_postgres
    mine = uuid.UUID(uploaded(org, filename="mine.md")["id"])
    theirs = uuid.UUID(uploaded(other, "owner", filename="theirs.md")["id"])
    me, them = org["developer"].user_id, other["owner"].user_id
    insert = (
        "INSERT INTO documents (id, tenant_id, filename, content_type, size_bytes, "
        "content_sha256, storage_key, created_by_type, created_by_user_id) VALUES "
        "($1, $2, 'x.txt', 'text/plain', 1, repeat('a', 64), $3, 'user', $4)"
    )

    def key(tenant: uuid.UUID, document: uuid.UUID) -> str:
        return f"tenants/{tenant}/documents/{document}/original"

    async with app_connection(pg) as conn:
        async with conn.transaction():
            await set_ctx(conn, org.tenant_id, me)
            assert await conn.fetchval("SELECT count(*) FROM documents") == 1
            # Even an explicit filter or id lookup for the other tenant finds nothing.
            assert await conn.fetchval(
                "SELECT count(*) FROM documents WHERE tenant_id = $1", other.tenant_id
            ) == 0  # fmt: skip
            assert await conn.fetchval("SELECT count(*) FROM documents WHERE id = $1", theirs) == 0
            # Soft-deleting the other tenant's row matches nothing.
            assert await conn.execute(
                "UPDATE documents SET deleted_at = now(), deleted_by_type = 'user', "
                "deleted_by_user_id = $1 WHERE id = $2", me, theirs,
            ) == "UPDATE 0"  # fmt: skip
        # No context at all: nothing is visible.
        async with conn.transaction():
            assert await conn.fetchval("SELECT count(*) FROM documents") == 0

        # Forged tenant, forged tenant and user, another person's user id, and no context.
        new = uuid.uuid4()
        for tenant, user in ((other.tenant_id, me), (other.tenant_id, them), (org.tenant_id, them)):
            with pg_error("42501", "row-level security"):
                async with conn.transaction():
                    await set_ctx(conn, org.tenant_id, me)
                    await conn.execute(insert, new, tenant, key(tenant, new), user)
        with pg_error("42501", "row-level security"):
            async with conn.transaction():
                await conn.execute(insert, new, org.tenant_id, key(org.tenant_id, new), me)
        # A row can't point at another tenant's (or another document's) object.
        for bad_key in (key(other.tenant_id, new), key(org.tenant_id, theirs), "tenants/x/y"):
            with pg_error("23514", "ck_documents_storage_key"):
                async with conn.transaction():
                    await set_ctx(conn, org.tenant_id, me)
                    await conn.execute(insert, new, org.tenant_id, bad_key, me)
        # The same statement with the caller's own tenant, user and key is accepted, so the
        # refusals above come from the policy and the constraint, not from the statement.
        tx = conn.transaction()
        await tx.start()
        await set_ctx(conn, org.tenant_id, me)
        await conn.execute(insert, new, org.tenant_id, key(org.tenant_id, new), me)
        await tx.rollback()

    assert [r["id"] for r in await rows(pg, org.tenant_id)] == [mine]
    assert [r["id"] for r in await rows(pg, other.tenant_id)] == [theirs]


async def test_database_rules_for_deletion_and_immutability(
    org: Org, migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    pg = migrated_postgres
    live = uuid.UUID(uploaded(org, filename="live.md")["id"])
    gone = uuid.UUID(uploaded(org, filename="gone.md")["id"])
    assert org.delete(f"/v1/documents/{gone}", "developer").status_code == 204
    me, someone_else = org["developer"].user_id, org["member"].user_id

    async def attempt(statement: str, *args: Any) -> None:
        async with app_connection(pg) as conn, conn.transaction():
            await set_ctx(conn, org.tenant_id, me)
            await conn.execute(statement, *args)

    # No physical deletion for the runtime role.
    for statement in ("DELETE FROM documents", "TRUNCATE documents"):
        with pg_error("42501", "permission denied"):
            await attempt(statement)
    # Metadata is immutable: no column privilege beyond the deletion fields.
    for column, value in (
        ("filename", "'renamed.md'"), ("size_bytes", "1"), ("storage_key", "'tenants/a/b'"),
        ("tenant_id", f"'{uuid.uuid4()}'"), ("content_sha256", "repeat('b', 64)"),
        ("created_by_user_id", f"'{someone_else}'"), ("created_at", "now()"),
    ):  # fmt: skip
        with pg_error("42501", "permission denied"):
            await attempt(f"UPDATE documents SET {column} = {value} WHERE id = $1", live)
    # A deletion can't be attributed to someone else.
    with pg_error("42501", "row-level security"):
        await attempt(
            "UPDATE documents SET deleted_at = now(), deleted_by_type = 'user', "
            "deleted_by_user_id = $1 WHERE id = $2", someone_else, live,
        )  # fmt: skip
    # A deleted document can't be undeleted or changed again.
    with pg_error("42501", "can no longer change"):
        await attempt(
            "UPDATE documents SET deleted_at = NULL, deleted_by_type = NULL, "
            "deleted_by_user_id = NULL WHERE id = $1", gone,
        )  # fmt: skip
    with pg_error("42501", "can no longer change"):
        await attempt(
            "UPDATE documents SET deleted_at = now(), deleted_by_user_id = $1 WHERE id = $2",
            me, gone,
        )  # fmt: skip
    # An update that does not delete is refused.
    with pg_error("42501", "only permitted change"):
        await attempt("UPDATE documents SET deleted_at = NULL WHERE id = $1", live)

    # Other runtime roles have no access at all.
    for role in ("nexus_recon", "nexus_ledger"):
        async with as_role(pg, role) as conn:
            with pg_error("42501", "permission denied"):
                await conn.fetchval("SELECT count(*) FROM documents")
    # The migration role owns the table but has no policy under forced RLS, and can't truncate.
    assert await owner_conn.fetchval("SELECT count(*) FROM documents") == 0
    # Since migration 0014 other tables reference documents, so a plain TRUNCATE is refused by
    # PostgreSQL itself; CASCADE would include them, and every table involved refuses TRUNCATE.
    with pg_error("0A000", "referenced in a foreign key"):
        await owner_conn.execute("TRUNCATE documents")
    with pg_error("42501", "append-only"):
        await owner_conn.execute("TRUNCATE documents CASCADE")
    assert await owner_conn.execute("DELETE FROM documents") == "DELETE 0"

    state = {r["id"]: r["deleted_at"] is not None for r in await rows(pg, org.tenant_id)}
    assert state == {live: False, gone: True}


# ================================================================== storage failures


class _FailingStorage:
    """Wraps the app's storage; fails the next ``put`` or ``delete`` on demand."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.fail_put: Exception | None = None
        self.fail_delete = False
        self.puts: list[str] = []
        self.deletes: list[str] = []

    async def put(self, key: str, data: bytes, **kw: Any) -> Any:
        self.puts.append(key)
        if self.fail_put is not None:
            raise self.fail_put
        return await self.real.put(key, data, **kw)

    async def delete(self, key: str) -> None:
        self.deletes.append(key)
        if self.fail_delete:
            raise StorageError("delete failed for a secret bucket")
        await self.real.delete(key)


def _wrap_storage(client: TestClient) -> _FailingStorage:
    service = client.app.state.documents  # type: ignore[attr-defined]
    wrapped = _FailingStorage(service.storage)
    service.storage = wrapped
    return wrapped


@pytest.mark.parametrize(
    "failure",
    [
        StorageError("put failed for tenants/secret-bucket-name/key"),
        ConnectionError("cannot reach http://seaweedfs:8333"),
        TimeoutError("storage timed out"),
    ],
    ids=["storage-error", "connection-error", "timeout"],
)
async def test_storage_failure_is_a_503_and_records_nothing(
    org: Org, client: TestClient, migrated_postgres: PostgresInfo,
    owner_conn: asyncpg.Connection, failure: Exception,
) -> None:  # fmt: skip
    storage = _wrap_storage(client)
    storage.fail_put = failure
    resp = upload(org, "developer")
    assert resp.status_code == 503
    assert resp.json() == {
        "type": "about:blank",
        "title": "Service Unavailable",
        "status": 503,
        "detail": "Document storage is temporarily unavailable",
        "code": "storage_unavailable",
    }
    # Nothing from the storage error reaches the client.
    assert "secret-bucket" not in resp.text
    assert "seaweedfs" not in resp.text
    assert await rows(migrated_postgres, org.tenant_id) == []
    assert not [
        r
        for r in await audit_actions(owner_conn, org.tenant_id)
        if r["action"] == "document.uploaded"
    ]
    assert storage.deletes == []  # nothing was stored, so there is nothing to clean up

    # Storage recovers: the next upload works.
    storage.fail_put = None
    assert upload(org, "developer").status_code == 201


async def test_a_failed_metadata_write_removes_the_stored_object(
    org: Org, client: TestClient, infra: Infra, migrated_postgres: PostgresInfo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    storage = _wrap_storage(client)

    async def broken_insert(*_: Any, **__: Any) -> Any:
        raise RuntimeError("database write failed")

    monkeypatch.setattr(documents_repository, "insert", broken_insert)
    resp = upload(org, "developer")
    assert resp.status_code == 500
    assert "database write failed" not in resp.text
    (key,) = storage.puts
    assert storage.deletes == [key]  # the bytes were taken back out
    assert await stored(infra, key) is None
    assert await rows(migrated_postgres, org.tenant_id) == []


async def test_cleanup_failure_does_not_hide_the_original_error(
    org: Org, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _wrap_storage(client)
    storage.fail_delete = True

    async def broken_insert(*_: Any, **__: Any) -> Any:
        raise RuntimeError("database write failed")

    monkeypatch.setattr(documents_repository, "insert", broken_insert)
    resp = upload(org, "developer")
    assert resp.status_code == 500
    assert "secret bucket" not in resp.text
    assert len(storage.deletes) == 1


# ================================================================== hygiene


def test_content_and_filenames_stay_out_of_logs_and_errors(
    org: Org, client: TestClient, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    storage = _wrap_storage(client)
    bodies: list[str] = []
    with caplog.at_level("DEBUG"):
        document = uploaded(org, filename="board-minutes-secret.md")
        bodies.append(upload(org, "viewer", "board-minutes-secret.md").text)
        bodies.append(upload(org, "developer", "board-minutes-secret.pdf").text)
        storage.fail_put = StorageError("put failed")
        bodies.append(upload(org, "developer", "board-minutes-secret.md").text)
        storage.fail_put = None
        org.delete(f"/v1/documents/{document['id']}", "developer")
        bodies.append(org.get(f"/v1/documents/{document['id']}", "developer").text)
    captured = capsys.readouterr()
    # The server's output only. The test's own HTTP client ("httpx") logs the URL it called,
    # query string included; that is the client's log, not the application's.
    server_lines = [
        line
        for line in (captured.out + captured.err).splitlines()
        if "[httpx]" not in line and "HTTP Request:" not in line
    ]
    logs = "\n".join(server_lines) + "\n".join(
        r.getMessage() + " " + json.dumps(r.__dict__, default=str)
        for r in caplog.records
        if r.name != "httpx"
    )
    assert "document_storage_put_failed" in logs  # the logs were captured
    assert "http_request" in logs  # including the application's access log
    for secret in (SECRET_LINE, "ninth of March", "board-minutes-secret"):
        assert secret not in logs
        assert all(secret not in body for body in bodies)
