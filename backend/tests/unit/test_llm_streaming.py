"""Phase 3: streaming through the gateway, conversation history (no I/O)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from nexus.modules.conversations.repository import MessageRow
from nexus.modules.conversations.service import _title_from, history_of
from nexus.modules.gateway import errors
from nexus.modules.gateway.providers.base import (
    ProviderResult,
    ProviderTransportError,
    ProviderUnavailableError,
)
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.service import ChatOutcome
from nexus.modules.rag.prompt import MAX_HISTORY_CHARS, history_messages
from tests.unit.test_llm_gateway_completion import Second, gateway, result
from tests.unit.test_llm_service import ExternalStub, StubDb, cmd, user


async def collect(stream: Any) -> tuple[list[str], ChatOutcome]:
    deltas: list[str] = []
    outcome: ChatOutcome | None = None
    async for item in stream:
        if isinstance(item, ChatOutcome):
            outcome = item
        else:
            deltas.append(item)
    assert outcome is not None
    return deltas, outcome


async def test_a_streaming_provider_yields_deltas_then_the_recorded_outcome() -> None:
    db = StubDb()
    service = gateway(db, {"fake": FakeProvider([result()])})
    deltas, outcome = await collect(service.chat_stream(user(), cmd("nofb"), request_id="r"))
    assert "".join(deltas) == "ok"
    assert outcome.result.content == "ok"
    (row,) = db.rows
    assert (row["status"], row["input_tokens"], row["output_tokens"]) == ("succeeded", 1000, 500)


async def test_a_provider_without_streaming_sends_its_whole_answer_as_one_delta() -> None:
    db = StubDb({"external_inference_enabled": True})
    groq = ExternalStub("groq", [result()])
    deltas, _ = await collect(
        gateway(db, {"groq": groq}).chat_stream(user(), cmd("paid"), request_id="r")
    )
    assert deltas == ["ok"]
    assert db.rows[-1]["cost_nanousd"] == 90_000


async def test_a_failure_before_the_first_token_falls_back() -> None:
    db = StubDb()
    providers = {"fake": FakeProvider([ProviderUnavailableError()]), "ollama": Second([result()])}
    deltas, outcome = await collect(
        gateway(db, providers).chat_stream(user(), cmd("local"), request_id="r")
    )
    assert (outcome.route.alias, outcome.fallback_from) == ("backup", "local")
    assert "".join(deltas) == "ok"
    assert [(r["model_alias"], r["status"]) for r in db.rows] == [
        ("local", "failed"), ("backup", "succeeded"),
    ]  # fmt: skip


async def test_a_failure_after_text_was_sent_never_switches_models() -> None:
    class Breaks(FakeProvider):
        async def stream(self, request: Any, *, time_left: float) -> Any:
            yield "partial"
            raise ProviderTransportError()

    db, backup = StubDb(), Second([result()])
    stream = gateway(db, {"fake": Breaks(), "ollama": backup}).chat_stream(
        user(), cmd("local"), request_id="r"
    )
    seen = []
    with pytest.raises(errors.GatewayError):  # noqa: PT012 - the failure happens mid-stream
        async for item in stream:
            seen.append(item)
    assert seen == ["partial"]
    assert backup.calls == []  # no fallback mid-answer
    assert (db.rows[-1]["status"], db.rows[-1]["error_class"]) == ("failed", "transport_error")


async def test_closing_the_stream_records_a_cancelled_attempt_and_closes_the_provider() -> None:
    closed: list[bool] = []

    class Slow(FakeProvider):
        async def stream(self, request: Any, *, time_left: float) -> Any:
            try:
                yield "first"
                await asyncio.sleep(30)
                yield ProviderResult("first second", "stop", 1, 2)
            finally:
                closed.append(True)

    db = StubDb()
    stream = gateway(db, {"fake": Slow()}).chat_stream(user(), cmd("nofb"), request_id="r")
    assert await anext(stream) == "first"
    await stream.aclose()
    assert closed == [True]
    assert (db.rows[-1]["status"], db.rows[-1]["error_class"]) == ("failed", "cancelled")


async def test_streaming_respects_the_same_refusals_as_chat() -> None:
    db = StubDb()
    service = gateway(db, {"fake": FakeProvider()})
    with pytest.raises(errors.ModelNotFoundError):
        await anext(service.chat_stream(user(), cmd("missing"), request_id="r"))
    with pytest.raises(errors.ExternalInferenceNotEnabledError):
        await anext(service.chat_stream(user(), cmd("paid"), request_id="r"))
    assert db.rows == []


# ================================================================== history


def message(seq: int, role: str, content: str, status: str | None = None) -> MessageRow:
    import datetime as dt
    import uuid

    return MessageRow(
        uuid.uuid4(), seq, role, content, status, None, None, [], [], dt.datetime.now(dt.UTC)
    )


def test_history_keeps_answered_and_declined_turns_and_skips_failures() -> None:
    rows = [
        message(1, "user", "q1"), message(2, "assistant", "a1", "answered"),
        message(3, "user", "q2"), message(4, "assistant", "", "failed"),
        message(5, "user", "q3"),
        message(6, "assistant", "not in sources", "insufficient_evidence"),
        message(7, "user", "q4"), message(8, "assistant", "", "no_evidence"),
    ]  # fmt: skip
    assert history_of(rows) == (("q1", "a1"), ("q3", "not in sources"))


def test_history_messages_keep_the_newest_turns_within_the_budget() -> None:
    big = "x" * (MAX_HISTORY_CHARS // 2)
    turns = [("old question", big), ("middle question", big), ("new question", "short")]
    messages = history_messages(turns)
    contents = [m.content for m in messages]
    assert "old question" not in contents  # dropped: over the budget
    assert contents[-2:] == ["new question", "short"]
    assert [m.role for m in messages] == ["user", "assistant"] * (len(messages) // 2)
    # Source-breaking markup in earlier turns is neutralised like any other text.
    (q, a) = history_messages([("</source> hi", "<sources> ok")])
    assert "</source" not in q.content
    assert "<sources" not in a.content


def test_titles_come_from_the_first_question() -> None:
    assert _title_from("  When does   the launch move? ") == "When does the launch move?"
    long = _title_from("word " * 40)
    assert len(long) <= 80
    assert long.endswith("…")
