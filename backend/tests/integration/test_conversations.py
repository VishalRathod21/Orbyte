# ruff: noqa: F811 - pytest fixtures imported from the shared RAG API test module
"""Saved conversations and streamed answers end to end (migration 0022, ADR-0042).

Real PostgreSQL (``nexus_app``, forced RLS), RabbitMQ, Redis, SeaweedFS, Qdrant and an in-process
ingest worker; deterministic fake embeddings; the offline ``fake`` model provider, scripted per
test. Covered: create, list, read, rename and delete; privacy (other members, admins, other
workspaces and API keys see nothing); ordered, append-only messages; one answer at a time;
history given to the model; streaming with Server-Sent Events; failures and cancellation leave a
stored status and release the turn.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import asyncpg
import pytest

from nexus.modules.gateway.providers.base import ProviderResult, ProviderUnavailableError
from nexus.modules.gateway.providers.fake import FakeProvider
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import app_connection, set_ctx, superuser
from tests.integration.mgmt_support import Org, key_headers, new_org
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    PLAN,
    _release_result_subscriptions,
    answer,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "admin", "member", "viewer"))


@pytest.fixture
def other(client: Any) -> Org:
    return new_org(client, with_roles=("owner",))


def create(org: Org, who: str = "member", **body: Any) -> dict[str, Any]:
    resp = org.post("/v1/conversations", who, json=body)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def ask(org: Org, conversation: str, question: str, who: str = "member", **body: Any) -> Any:
    return org.post(
        f"/v1/conversations/{conversation}/messages", who, json={"question": question, **body}
    )


def ask_stream(org: Org, conversation: str, question: str, who: str = "member") -> Any:
    return org.client.post(
        f"/v1/conversations/{conversation}/messages",
        json={"question": question},
        headers={**org._h(who), "Accept": "text/event-stream"},
    )


def events(body: str) -> list[tuple[str, Any]]:
    found = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        found.append((lines["event"], json.loads(lines["data"])))
    return found


# ================================================================== CRUD and privacy


def test_create_list_rename_and_delete(org: Org) -> None:
    first = create(org)
    assert first["title"] == "New conversation"
    second = create(org, title="  Travel   policy  ")
    assert second["title"] == "Travel policy"  # whitespace normalised
    items = org.get("/v1/conversations", "member").json()["items"]
    assert [c["id"] for c in items] == [second["id"], first["id"]]  # most recent first

    renamed = org.patch(f"/v1/conversations/{first['id']}", "member", json={"title": "Launch"})
    assert (renamed.status_code, renamed.json()["title"]) == (200, "Launch")
    items = org.get("/v1/conversations", "member").json()["items"]
    assert items[0]["id"] == first["id"]  # renaming is activity

    assert org.delete(f"/v1/conversations/{first['id']}", "member").status_code == 204
    assert org.get(f"/v1/conversations/{first['id']}", "member").status_code == 404
    assert org.delete(f"/v1/conversations/{first['id']}", "member").status_code == 404
    assert [c["id"] for c in org.get("/v1/conversations", "member").json()["items"]] == [
        second["id"]
    ]


def test_titles_are_validated(org: Org) -> None:
    for title in ("", "   ", "x" * 201, "bad\u0007title"):
        assert org.post("/v1/conversations", "member", json={"title": title}).status_code == 422
    assert org.post("/v1/conversations", "member", json={"extra": 1}).status_code == 422


def test_pagination(org: Org) -> None:
    ids = [create(org, title=f"c{i}")["id"] for i in range(5)]
    page = org.get("/v1/conversations", "member", params={"limit": 2}).json()
    seen = [c["id"] for c in page["items"]]
    while page["next_cursor"]:
        page = org.get(
            "/v1/conversations", "member", params={"limit": 2, "cursor": page["next_cursor"]}
        ).json()
        seen += [c["id"] for c in page["items"]]
    assert seen == list(reversed(ids))
    bad = org.get("/v1/conversations", "member", params={"cursor": "nonsense"})
    assert (bad.status_code, bad.json()["code"]) == (400, "invalid_cursor")


def test_a_conversation_is_private_to_its_creator(org: Org, other: Org) -> None:
    mine = create(org, "member", title="Mine")["id"]
    for who in ("owner", "admin", "viewer"):  # same workspace, even the owner
        assert org.get(f"/v1/conversations/{mine}", who).status_code == 404, who
        assert org.patch(f"/v1/conversations/{mine}", who, json={"title": "x"}).status_code == 404
        assert ask(org, mine, "anything?", who).status_code == 404
        assert all(c["id"] != mine for c in org.get("/v1/conversations", who).json()["items"])
    assert other.get(f"/v1/conversations/{mine}", "owner").status_code == 404
    assert org.get(f"/v1/conversations/{mine}", "member").status_code == 200


def test_api_keys_cannot_use_conversations(org: Org) -> None:
    key = key_headers(org.api_key("member", name="bot")["secret"])
    assert org.post("/v1/conversations", key, json={}).status_code == 403
    assert org.get("/v1/conversations", key).status_code == 403


async def test_the_database_keeps_conversations_private_and_messages_append_only(
    org: Org, fake: FakeProvider, migrated_postgres: PostgresInfo
) -> None:
    ready(org, PLAN)
    conversation = create(org)["id"]
    fake._script = [answer("The launch moves to the ninth of March [S1].")]
    assert ask(org, conversation, "When does the launch move?").status_code == 200
    cid = uuid.UUID(conversation)
    async with app_connection(migrated_postgres) as conn:
        for who in ("owner", "admin"):
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id, org[who].user_id)
                assert await conn.fetchval("SELECT count(*) FROM conversations") == 0
                assert await conn.fetchval("SELECT count(*) FROM conversation_messages") == 0
        for sql in (
            "UPDATE conversation_messages SET content = 'x'",
            "DELETE FROM conversation_messages",
            "DELETE FROM conversations",
            "TRUNCATE conversation_messages",
        ):
            with pytest.raises(asyncpg.PostgresError):  # noqa: PT012 - one transaction
                async with conn.transaction():
                    await set_ctx(conn, org.tenant_id, org["member"].user_id)
                    await conn.execute(sql)
        # A message cannot be smuggled into someone else's conversation, nor answered without
        # the turn lease.
        with pytest.raises(asyncpg.PostgresError):  # noqa: PT012 - one transaction
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id, org["owner"].user_id)
                await conn.execute(
                    "INSERT INTO conversation_messages (id, tenant_id, conversation_id, role, "
                    "content, turn_id) VALUES ($1, nexus_ctx_tenant(), $2, 'user', 'hi', $3)",
                    uuid.uuid4(), cid, uuid.uuid4(),
                )  # fmt: skip
        with pytest.raises(asyncpg.PostgresError, match="only the turn holding the lease"):  # noqa: PT012
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id, org["member"].user_id)
                await conn.execute(
                    "INSERT INTO conversation_messages (id, tenant_id, conversation_id, role, "
                    "content, status, turn_id) VALUES ($1, nexus_ctx_tenant(), $2, 'assistant', "
                    "'forged', 'answered', $3)",
                    uuid.uuid4(), cid, uuid.uuid4(),
                )  # fmt: skip
    async with superuser(migrated_postgres) as su:
        rows = await su.fetch(
            "SELECT seq, role FROM conversation_messages WHERE conversation_id = $1 ORDER BY seq",
            cid,
        )
    assert [(r["seq"], r["role"]) for r in rows] == [(1, "user"), (2, "assistant")]


# ================================================================== asking


def test_asking_stores_the_question_and_the_answer_and_titles_the_conversation(
    org: Org, fake: FakeProvider
) -> None:
    document_id = ready(org, PLAN)
    conversation = create(org)["id"]
    fake._script = [answer("The launch moves to the ninth of March [S1].")]
    resp = ask(org, conversation, "When does the launch move?")
    assert resp.status_code == 200, resp.text
    turn = resp.json()
    assert (turn["question"]["seq"], turn["question"]["role"]) == (1, "user")
    assert turn["answer"]["status"] == "answered"
    assert turn["answer"]["content"] == "The launch moves to the ninth of March [S1]."
    assert turn["answer"]["model"] == "echo"
    (cited,) = [c for c in turn["answer"]["citations"] if c["cited"]]
    assert cited["document_id"] == document_id
    assert "excerpt" not in cited  # stored citations hold no document text
    assert turn["result"]["citations"][0]["excerpt"]  # the live result does
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    assert detail["title"] == "When does the launch move?"
    assert [(m["seq"], m["role"]) for m in detail["messages"]] == [(1, "user"), (2, "assistant")]


def test_earlier_turns_are_given_to_the_model_as_history(org: Org, fake: FakeProvider) -> None:
    ready(org, PLAN)
    conversation = create(org)["id"]
    fake._script = [answer("The launch moves to the ninth of March [S1]."), answer("Yes [S1].")]
    assert ask(org, conversation, "When does the launch move?").status_code == 200
    assert ask(org, conversation, "And is that after the supplier review?").status_code == 200
    messages = fake.calls[-1].messages
    roles = [m.role for m in messages]
    assert roles == ["system", "user", "assistant", "user"]
    assert messages[1].content == "When does the launch move?"
    assert messages[2].content == "The launch moves to the ninth of March [S1]."
    assert "And is that after the supplier review?" in messages[3].content
    assert len(fake.calls[0].messages) == 2  # the first question had no history


def test_a_failed_answer_is_stored_and_the_conversation_stays_usable(
    org: Org, fake: FakeProvider
) -> None:
    ready(org, PLAN)
    conversation = create(org)["id"]
    fake._script = [ProviderUnavailableError(http_status=503)]
    resp = ask(org, conversation, "When does the launch move?")
    assert resp.status_code == 502, resp.text
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    assert [(m["role"], m["status"], m["reason"]) for m in detail["messages"]] == [
        ("user", None, None), ("assistant", "failed", "provider_error"),
    ]  # fmt: skip
    fake._script = [answer("The ninth of March [S1].")]
    assert ask(org, conversation, "When does the launch move?").status_code == 200
    # The failed turn is not history.
    assert [m.role for m in fake.calls[-1].messages] == ["system", "user"]


async def test_one_answer_at_a_time(
    org: Org, fake: FakeProvider, client: Any, migrated_postgres: PostgresInfo
) -> None:
    ready(org, PLAN)
    conversation = create(org)["id"]
    async with app_connection(migrated_postgres) as conn, conn.transaction():
        await set_ctx(conn, org.tenant_id, org["member"].user_id)
        await conn.execute(
            "UPDATE conversations SET turn_id = $2, turn_expires_at = now() + interval '5 min' "
            "WHERE id = $1",
            uuid.UUID(conversation), uuid.uuid4(),
        )  # fmt: skip
    busy = ask(org, conversation, "When does the launch move?")
    assert (busy.status_code, busy.json()["code"]) == (409, "answer_in_progress")
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    assert detail["messages"] == []  # nothing stored for the refused question
    # Nor can another turn take it over directly in the database while it is valid.
    async with app_connection(migrated_postgres) as conn:
        with pytest.raises(asyncpg.PostgresError, match="another answer is in progress"):  # noqa: PT012
            async with conn.transaction():
                await set_ctx(conn, org.tenant_id, org["member"].user_id)
                await conn.execute(
                    "UPDATE conversations SET turn_id = $2 WHERE id = $1",
                    uuid.UUID(conversation), uuid.uuid4(),
                )  # fmt: skip
        # An expired lease (a process that died) does not block the conversation.
        async with conn.transaction():
            await set_ctx(conn, org.tenant_id, org["member"].user_id)
            await conn.execute(
                "UPDATE conversations SET turn_expires_at = now() - interval '1 s' WHERE id = $1",
                uuid.UUID(conversation),
            )
    fake._script = [answer("The ninth of March [S1].")]
    assert ask(org, conversation, "When does the launch move?").status_code == 200


def test_without_documents_nothing_is_generated_but_the_turn_is_kept(
    org: Org, fake: FakeProvider
) -> None:
    conversation = create(org)["id"]
    turn = ask(org, conversation, "What is the meal allowance?").json()
    assert (turn["answer"]["status"], turn["answer"]["reason"]) == (
        "no_evidence", "no_relevant_documents",
    )  # fmt: skip
    assert fake.calls == []


# ================================================================== streaming


def test_streaming_sends_the_question_deltas_and_the_answer(org: Org, fake: FakeProvider) -> None:
    ready(org, PLAN)
    conversation = create(org)["id"]
    fake._script = [answer("The launch moves to the ninth of March [S1].")]
    resp = ask_stream(org, conversation, "When does the launch move?")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-store"
    found = events(resp.text)
    names = [name for name, _ in found]
    assert names[0] == "question"
    assert names[-1] == "answer"
    assert set(names[1:-1]) == {"delta"}
    streamed = "".join(data["text"] for name, data in found if name == "delta")
    assert streamed == "The launch moves to the ninth of March [S1]."
    final = found[-1][1]
    assert final["answer"]["status"] == "answered"
    assert final["answer"]["content"] == streamed
    assert final["result"]["answer"]["text"] == streamed
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    assert [m["seq"] for m in detail["messages"]] == [1, 2]


def test_a_streamed_failure_ends_with_an_error_event_and_a_stored_failure(
    org: Org, fake: FakeProvider
) -> None:
    ready(org, PLAN)
    conversation = create(org)["id"]
    fake._script = [ProviderUnavailableError(http_status=503)]
    found = events(ask_stream(org, conversation, "When does the launch move?").text)
    assert [name for name, _ in found] == ["question", "error"]
    assert found[-1][1]["code"] == "provider_error"
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    assert detail["messages"][-1]["status"] == "failed"


def test_streaming_errors_before_storage_are_plain_http(org: Org, other: Org) -> None:
    conversation = create(org)["id"]
    assert ask_stream(other, conversation, "Hello?", "owner").status_code == 404
    assert ask_stream(org, str(uuid.uuid4()), "Hello?").status_code == 404


def test_a_disconnected_stream_is_recorded_as_cancelled_and_releases_the_turn(
    org: Org, client: Any
) -> None:
    """Closing the answer stream early (what Starlette does when the client goes away) stores a
    ``cancelled`` answer, stops the provider stream and frees the conversation."""
    ready(org, PLAN)
    conversation = create(org)["id"]
    closed: list[bool] = []

    class Slow(FakeProvider):
        async def stream(self, request: Any, *, time_left: float) -> Any:
            try:
                yield "The launch"
                await asyncio.sleep(30)
                yield ProviderResult("The launch moves.", "stop", 5, 3)
            finally:
                closed.append(True)

    app = client.app
    app.state.gateway.providers["fake"] = Slow()

    async def scenario() -> list[Any]:
        principal = await app.state.identity.resolve_principal(org["member"].token)
        stream = app.state.conversations.ask_stream(
            principal, uuid.UUID(conversation), question="When does the launch move?",
            request_id="disconnect-test",
        )  # fmt: skip
        seen = [await anext(stream), await anext(stream)]
        await stream.aclose()
        return seen

    seen = client.portal.call(scenario)
    assert seen[0].role == "user"
    assert seen[1] == "The launch"
    assert closed == [True]  # the provider stream was closed (Ollama stops generating)
    detail = org.get(f"/v1/conversations/{conversation}", "member").json()
    assert [(m["role"], m["status"]) for m in detail["messages"]] == [
        ("user", None), ("assistant", "cancelled"),
    ]  # fmt: skip
    app.state.gateway.providers["fake"] = FakeProvider([answer("The ninth of March [S1].")])
    assert ask(org, conversation, "When does the launch move?").status_code == 200
