"""``/v1/conversations``: saved conversations and streamed answers (Phase 3, ADR-0042).

User sessions only (a conversation belongs to a person); ``chat:use`` and ``documents:read``.
Each conversation is visible to its creator alone.

``POST /v1/conversations/{id}/messages`` answers a question in the conversation. With
``Accept: text/event-stream`` it streams Server-Sent Events:

* ``question``: the stored question message;
* ``delta``: ``{"text": "..."}``, the answer as it is generated (a draft: show it, then replace it
  with the final answer);
* ``answer``: ``{"message": <stored answer>, "result": <the same body as POST /v1/rag/query>}``;
* ``error``: ``{"status", "code", "detail", "retry_after"}`` when the answer failed after the
  question was stored (the stored answer then has status ``failed``); ``retry_after`` is the
  seconds a rate-limited caller should wait, or null.

Errors before anything was stored (not found, an answer already in progress, validation) are
ordinary HTTP problem responses. Without that header the endpoint answers once, as JSON.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nexus.core.logging import get_logger
from nexus.core.metrics import CONVERSATION_STREAMS
from nexus.core.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from nexus.core.security.authorization import AuthorizationDenied, authorize
from nexus.core.security.principal import Principal
from nexus.modules.conversations.errors import ConversationError
from nexus.modules.conversations.repository import ConversationRow, MessageRow
from nexus.modules.conversations.service import (
    MAX_TITLE_CHARS,
    ConversationService,
    Turn,
)
from nexus.modules.documents.repository import shown_citation
from nexus.modules.documents.retrieval import MAX_QUERY_CHARS
from nexus.modules.gateway.errors import GatewayError
from nexus.modules.identity.deps import IdentityDep, MetaDep, require
from nexus.modules.identity.errors import ForbiddenError
from nexus.modules.rag.errors import RagError
from nexus.modules.rag.router import QueryResponse, _response
from nexus.modules.rag.service import DEFAULT_LIMIT, MAX_LIMIT

log = get_logger(__name__)
router = APIRouter(prefix="/v1/conversations", tags=["conversations"])


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _clean_title(value: str | None) -> str | None:
    if value is None:
        return None
    title = " ".join(value.split())
    if not title:
        raise ValueError("the title is empty")
    if any(ord(ch) < 32 for ch in title):
        raise ValueError("the title contains a control character")
    return title


class ConversationIn(_Strict):
    title: str | None = Field(default=None, max_length=MAX_TITLE_CHARS)

    _title = field_validator("title")(lambda cls, v: _clean_title(v))


class RenameIn(_Strict):
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)

    _title = field_validator("title")(lambda cls, v: _clean_title(v))


class AskIn(_Strict):
    question: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    model: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,63}$")

    @field_validator("question")
    @classmethod
    def _check(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the question is empty")
        if "\x00" in value:
            raise ValueError("the question contains a NUL character")
        return value


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str
    created_at: datetime
    updated_at: datetime


class ConversationPageOut(BaseModel):
    items: list[ConversationOut]
    next_cursor: str | None


class StoredCitationOut(BaseModel):
    """What is kept about a source: metadata and a link, not the text (see ADR-0042)."""

    label: str
    document_id: uuid.UUID
    document_url: str
    chunk_id: uuid.UUID
    chunk_index: int
    char_start: int
    char_end: int
    filename: str
    score: float
    cited: bool
    flags: list[str]
    document_trust: str
    hop: int
    found_by: str
    # Milestone 4 (E-1): is the source still there? available | deleted | quarantined |
    # unavailable (not visible in this workspace); Milestone 4.1: purged (the file name is then a
    # placeholder). Answers just given cite live sources.
    availability: str = "available"


class ConversationMessageOut(BaseModel):
    id: uuid.UUID
    seq: int
    role: Literal["user", "assistant"]
    content: str
    # Assistant messages only: the answer status (as POST /v1/rag/query, plus "failed" and
    # "cancelled") and why.
    status: str | None
    reason: str | None
    model: str | None
    citations: list[StoredCitationOut]
    unsupported_sentences: list[str]
    created_at: datetime


class ConversationDetailOut(ConversationOut):
    messages: list[ConversationMessageOut]


class TurnOut(BaseModel):
    question: ConversationMessageOut
    answer: ConversationMessageOut
    # The live answer with excerpts, exactly as POST /v1/rag/query returns it.
    result: QueryResponse


def _conversation_out(row: ConversationRow) -> ConversationOut:
    return ConversationOut(
        id=row.id, title=row.title, created_at=row.created_at, updated_at=row.updated_at
    )


def _message_out(
    row: MessageRow, states: Mapping[str, str] | None = None
) -> ConversationMessageOut:
    return ConversationMessageOut(
        id=row.id,
        seq=row.seq,
        role=row.role,
        content=row.content,
        status=row.status,
        reason=row.reason,
        model=row.model_alias,
        citations=[
            StoredCitationOut(
                **shown_citation(c, state),
                document_url=f"/v1/documents/{c['document_id']}",
                availability=state,
            )
            for c in row.citations
            for state in [
                states.get(str(c["document_id"]), "unavailable")
                if states is not None
                else "available"
            ]
        ],
        unsupported_sentences=list(row.unsupported),
        created_at=row.created_at,
    )


def _turn_out(turn: Turn, request_id: str) -> TurnOut:
    assert turn.result is not None  # noqa: S101 - a finished turn always has its result
    return TurnOut(
        question=_message_out(turn.question),
        answer=_message_out(turn.answer),
        result=_response(turn.result, request_id),
    )


def get_conversations(request: Request) -> ConversationService:
    service: ConversationService = request.app.state.conversations
    return service


ConversationsDep = Annotated[ConversationService, Depends(get_conversations)]
Chatter = Annotated[Principal, Depends(require("chat:use"))]
NO_STORE = {"Cache-Control": "no-store"}


async def _require_reader(principal: Principal, identity: Any, meta: Any) -> None:
    try:
        authorize(principal, "documents:read", allow_api_key=False)
    except AuthorizationDenied as exc:
        await identity.record_denial(principal, "documents:read", meta, reason=exc.reason.value)
        raise ForbiddenError() from None


@router.post("", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
async def create_conversation(
    body: ConversationIn, principal: Chatter, conversations: ConversationsDep
) -> ConversationOut:
    return _conversation_out(await conversations.create(principal, title=body.title))


@router.get("", response_model=ConversationPageOut)
async def list_conversations(
    principal: Chatter,
    conversations: ConversationsDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> ConversationPageOut:
    """The caller's own conversations, most recently active first."""
    page = await conversations.list(principal, limit=limit, cursor=cursor)
    return ConversationPageOut(
        items=[_conversation_out(r) for r in page.items], next_cursor=page.next_cursor
    )


@router.get("/{conversation_id}", response_model=ConversationDetailOut)
async def get_conversation(
    conversation_id: uuid.UUID, principal: Chatter, conversations: ConversationsDep
) -> JSONResponse:
    found = await conversations.get(principal, conversation_id)
    states = await conversations.citation_states(principal, found.messages)
    body = ConversationDetailOut(
        **_conversation_out(found.row).model_dump(),
        messages=[_message_out(m, states) for m in found.messages],
    )
    return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)


@router.patch("/{conversation_id}", response_model=ConversationOut)
async def rename_conversation(
    conversation_id: uuid.UUID, body: RenameIn, principal: Chatter,
    conversations: ConversationsDep,
) -> ConversationOut:  # fmt: skip
    return _conversation_out(
        await conversations.rename(principal, conversation_id, title=body.title)
    )


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: uuid.UUID, principal: Chatter, conversations: ConversationsDep,
    meta: MetaDep,
) -> Response:  # fmt: skip
    await conversations.delete(principal, conversation_id, meta=meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _event(name: str, data: Any) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


@router.post("/{conversation_id}/messages", response_model=TurnOut)
async def ask(  # noqa: PLR0917 - request, auth and services
    conversation_id: uuid.UUID,
    body: AskIn,
    request: Request,
    principal: Chatter,
    conversations: ConversationsDep,
    identity: IdentityDep,
    meta: MetaDep,
) -> Response:
    await _require_reader(principal, identity, meta)
    request_id = getattr(request.state, "request_id", None) or uuid.uuid4().hex
    if "text/event-stream" not in request.headers.get("accept", ""):
        turn = await conversations.ask(
            principal, conversation_id, question=body.question, model=body.model,
            limit=body.limit, request_id=request_id,
        )  # fmt: skip
        return JSONResponse(_turn_out(turn, request_id).model_dump(mode="json"), headers=NO_STORE)

    stream = conversations.ask_stream(
        principal, conversation_id, question=body.question, model=body.model,
        limit=body.limit, request_id=request_id,
    )  # fmt: skip
    # The first item (the stored question) is awaited here, so that "not found" and "answer in
    # progress" are ordinary HTTP errors rather than events in a 200 stream.
    first = await anext(stream)
    assert isinstance(first, MessageRow)  # noqa: S101 - the stream starts with the question

    async def events() -> AsyncIterator[bytes]:
        CONVERSATION_STREAMS.add(1)
        yield _event("question", _message_out(first).model_dump(mode="json"))
        try:
            async for item in stream:
                if isinstance(item, str):
                    yield _event("delta", {"text": item})
                elif isinstance(item, Turn):
                    yield _event("answer", _turn_out(item, request_id).model_dump(mode="json"))
        except (GatewayError, RagError, ConversationError) as exc:
            err: Any = exc
            yield _event(
                "error",
                {"status": err.status, "code": err.code,
                 "detail": getattr(err, "message", None) or err.detail,
                 # A rate limit's wait, as the Retry-After header would carry it.
                 "retry_after": getattr(err, "retry_after", None)},
            )  # fmt: skip
        finally:
            CONVERSATION_STREAMS.add(-1)
            await stream.aclose()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={**NO_STORE, "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


async def _conversation_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, ConversationError) else ConversationError()
    body = {
        "type": "about:blank",
        "title": err.title,
        "status": err.status,
        "detail": err.message,
        "code": err.code,
    }
    return JSONResponse(body, status_code=err.status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(ConversationError, _conversation_error)
