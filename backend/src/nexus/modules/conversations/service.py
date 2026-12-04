"""Conversations: saved question-and-answer threads over the workspace's documents (ADR-0042).

A conversation belongs to the user who created it, in one workspace; nobody else can read it,
not even an owner (row-level security, migration 0022). Each question runs the same grounded
answering as ``POST /v1/rag/query`` (retrieval on the question alone, the same prompt rules,
parsing and validation), with the conversation's earlier answered turns given to the model as
bounded history.

**One answer at a time.** Asking takes the conversation's *turn lease* in the database (refused
with 409 ``answer_in_progress`` while another answer is running), records the question, runs the
answer, records the answer (or ``failed`` / ``cancelled``) and releases the lease. A process that
dies mid-answer leaves a lease that expires after the model's deadline plus a margin.

**What is stored.** The question, the answer text, its status and reason, the model alias, the
usage event id, unsupported sentences, and citation *metadata*: document and chunk ids, offsets,
file name, score, trust and flags. Excerpts of document text are not stored: they are shown
while the answer is fresh, and a reopened conversation links to the documents instead, so a
deleted or quarantined document's text does not live on in conversations.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.pagination import (
    DEFAULT_PAGE_SIZE,
    InvalidCursorError,
    decode_time_id_cursor,
    encode_cursor,
)
from nexus.core.security.principal import Principal
from nexus.core.tenancy import TenantDatabase
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.modules.conversations import repository as repo
from nexus.modules.conversations.errors import (
    AnswerInProgressError,
    ConversationNotFoundError,
    InvalidConversationCursorError,
    UserSessionRequiredError,
)
from nexus.modules.conversations.repository import ConversationRow, MessageRow
from nexus.modules.documents import repository as documents_repo
from nexus.modules.gateway.errors import GatewayError
from nexus.modules.rag.errors import RagError
from nexus.modules.rag.service import RagQuery, RagResult, RagService

log = get_logger(__name__)

DEFAULT_TITLE: Final = "New conversation"
MAX_TITLE_CHARS: Final = 200
AUTO_TITLE_CHARS: Final = 80
MAX_MESSAGES_PER_CONVERSATION: Final = 400  # 200 turns; then start a new conversation
LEASE_MARGIN_SECONDS: Final = 60
ANSWERED_STATUSES: Final = frozenset({"answered", "insufficient_evidence"})


@dataclass(frozen=True, slots=True)
class ConversationPage:
    items: list[ConversationRow]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class Conversation:
    row: ConversationRow
    messages: list[MessageRow]


@dataclass(frozen=True, slots=True)
class Turn:
    """The outcome of one question: both stored messages and the live result (with excerpts)."""

    question: MessageRow
    answer: MessageRow
    result: RagResult | None


def citation_records(result: RagResult) -> list[dict[str, Any]]:
    """What is kept about each source: metadata, never the source's text."""
    return [
        {
            "label": c.label,
            "document_id": str(c.chunk.document_id),
            "chunk_id": str(c.chunk.chunk_id),
            "chunk_index": c.chunk.chunk_index,
            "char_start": c.chunk.char_start,
            "char_end": c.chunk.char_end,
            "filename": c.chunk.filename,
            "score": c.chunk.score,
            "cited": c.cited,
            "flags": list(c.flags),
            "document_trust": c.chunk.trust_level,
            "hop": c.chunk.hop,
            "found_by": c.chunk.found_by,
        }
        for c in result.citations
    ]


def _title_from(question: str) -> str:
    words = " ".join(question.split())
    if len(words) <= AUTO_TITLE_CHARS:
        return words
    return words[: AUTO_TITLE_CHARS - 1].rsplit(" ", 1)[0] + "…"


def history_of(messages: Sequence[MessageRow]) -> tuple[tuple[str, str], ...]:
    """Earlier (question, answer) pairs whose answer was given or declined; failures skipped."""
    pairs: list[tuple[str, str]] = []
    pending: str | None = None
    for message in messages:
        if message.role == "user":
            pending = message.content
        elif pending is not None and message.status in ANSWERED_STATUSES and message.content:
            pairs.append((pending, message.content))
            pending = None
        else:
            pending = None
    return tuple(pairs)


class ConversationService:
    def __init__(self, db: TenantDatabase, rag: RagService, audit: AuditService) -> None:
        self.db = db
        self.rag = rag
        self.audit = audit

    @staticmethod
    def _require_user(principal: Principal) -> uuid.UUID:
        if principal.user_id is None:  # defence in depth: the routes admit user sessions only
            raise UserSessionRequiredError()
        return principal.user_id

    # ------------------------------------------------------------------ CRUD

    async def create(self, principal: Principal, *, title: str | None) -> ConversationRow:
        self._require_user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            return await repo.create(session, uuid.uuid4(), title or DEFAULT_TITLE)

    async def list(
        self, principal: Principal, *, limit: int = DEFAULT_PAGE_SIZE, cursor: str | None = None
    ) -> ConversationPage:
        self._require_user(principal)
        try:
            after = decode_time_id_cursor(cursor) if cursor else None
        except InvalidCursorError:
            raise InvalidConversationCursorError() from None
        async with self.db.scoped(principal.tenant_context()) as session:
            rows = await repo.list_page(session, limit=limit + 1, after=after)
        more = len(rows) > limit
        items = rows[:limit]
        next_cursor = (
            encode_cursor(items[-1].updated_at.isoformat(), str(items[-1].id))
            if more and items
            else None
        )
        return ConversationPage(items, next_cursor)

    async def get(self, principal: Principal, conversation_id: uuid.UUID) -> Conversation:
        self._require_user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get(session, conversation_id)
            if row is None:
                raise ConversationNotFoundError()
            return Conversation(row, await repo.messages(session, conversation_id))

    async def citation_states(
        self, principal: Principal, messages: Sequence[MessageRow]
    ) -> dict[str, str]:
        """Milestone 4 (E-1): whether each document cited by these messages is still available."""
        ids = [i for m in messages for i in documents_repo.cited_document_ids(m.citations)]
        if not ids:
            return {}
        async with self.db.scoped(principal.tenant_context()) as session:
            return await documents_repo.citation_states(session, ids)

    async def rename(
        self, principal: Principal, conversation_id: uuid.UUID, *, title: str
    ) -> ConversationRow:
        self._require_user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.rename(session, conversation_id, title)
        if row is None:
            raise ConversationNotFoundError()
        return row

    async def delete(
        self, principal: Principal, conversation_id: uuid.UUID, *, meta: RequestMeta
    ) -> None:
        self._require_user(principal)
        async with self.db.scoped(principal.tenant_context()) as session:
            if not await repo.soft_delete(session, conversation_id):
                raise ConversationNotFoundError()
            await self.audit.record(
                session,
                tenant_id=principal.tenant_id,
                meta=meta,
                event=AuditEvent(
                    "conversation.deleted",
                    "success",
                    principal.actor_type.value,
                    actor_id=principal.actor_id,
                    session_id=principal.session_id,
                    resource_type="conversation",
                    resource_id=str(conversation_id),
                ),
            )

    # ------------------------------------------------------------------ asking

    def _lease_seconds(self, model: str | None) -> int:
        alias = model or self.rag.default_model
        route = self.rag.gateway.routes.get(alias) if alias else None
        deadline = self.rag.gateway.deadline_for(route) if route else 60.0
        # The gateway's deadline covers its retry; a fallback may run a second route.
        return int(deadline * 2) + LEASE_MARGIN_SECONDS

    async def _begin(
        self, principal: Principal, conversation_id: uuid.UUID, question: str, model: str | None
    ) -> tuple[uuid.UUID, MessageRow, tuple[tuple[str, str], ...]]:
        """Take the lease, record the question, and return the history before it."""
        self._require_user(principal)
        turn = uuid.uuid4()
        async with self.db.scoped(principal.tenant_context()) as session:
            row = await repo.get(session, conversation_id)
            if row is None:
                raise ConversationNotFoundError()
            earlier = await repo.messages(session, conversation_id)
            if len(earlier) + 2 > MAX_MESSAGES_PER_CONVERSATION:
                raise AnswerInProgressError(
                    "This conversation is full; start a new one", code="conversation_full"
                )
            try:
                taken = await repo.start_turn(
                    session, conversation_id, turn, lease_seconds=self._lease_seconds(model)
                )
            except repo.TurnInProgress:
                raise AnswerInProgressError() from None
            if not taken:
                raise ConversationNotFoundError()
            asked = await repo.add_message(
                session, conversation_id, role="user", content=question, turn_id=turn
            )
            if row.title == DEFAULT_TITLE and not earlier:
                await repo.rename(session, conversation_id, _title_from(question))
        return turn, asked, history_of(earlier)

    async def _finish(
        self,
        principal: Principal,
        conversation_id: uuid.UUID,
        turn: uuid.UUID,
        *,
        status: str,
        content: str = "",
        reason: str | None = None,
        result: RagResult | None = None,
    ) -> MessageRow:
        """Record the answer and release the lease, in one transaction."""
        answer = result.answer if result else None
        async with self.db.scoped(principal.tenant_context()) as session:
            stored = await repo.add_message(
                session,
                conversation_id,
                role="assistant",
                content=content,
                turn_id=turn,
                status=status,
                reason=reason,
                model_alias=answer.outcome.route.alias if answer and answer.outcome else None,
                usage_event_id=answer.outcome.id if answer and answer.outcome else None,
                citations=citation_records(result) if result else (),
                unsupported=answer.unsupported_sentences if answer else (),
            )
            await repo.end_turn(session, conversation_id, turn)
            await repo.touch(session, conversation_id)
        return stored

    async def _abandon(
        self, principal: Principal, conversation_id: uuid.UUID, turn: uuid.UUID, *, status: str,
        reason: str,
    ) -> MessageRow | None:  # fmt: skip
        """Best effort: record a failed or cancelled answer; the lease expires anyway."""
        try:
            return await self._finish(
                principal, conversation_id, turn, status=status, reason=reason
            )
        except Exception as exc:
            log.error("conversation_answer_not_recorded", exc_type=type(exc).__name__)
            return None

    async def ask(
        self,
        principal: Principal,
        conversation_id: uuid.UUID,
        *,
        question: str,
        model: str | None = None,
        limit: int = 5,
        request_id: str,
    ) -> Turn:
        turn, asked, history = await self._begin(principal, conversation_id, question, model)
        try:
            result = await self.rag.query(
                principal,
                RagQuery(question=question, limit=limit, model=model, history=history),
                request_id=request_id,
            )
        except (GatewayError, RagError) as exc:
            await self._abandon(principal, conversation_id, turn, status="failed", reason=exc.code)
            raise
        except BaseException:
            await asyncio.shield(
                self._abandon(
                    principal, conversation_id, turn, status="failed", reason="internal_error"
                )
            )
            raise
        answer = await self._finish(
            principal, conversation_id, turn, status=result.answer.status,
            content=result.answer.text or "", reason=result.answer.reason, result=result,
        )  # fmt: skip
        return Turn(asked, answer, result)

    async def ask_stream(
        self,
        principal: Principal,
        conversation_id: uuid.UUID,
        *,
        question: str,
        model: str | None = None,
        limit: int = 5,
        request_id: str,
    ) -> AsyncGenerator[MessageRow | str | Turn, None]:
        """Yields the stored question, then answer text deltas, then the finished :class:`Turn`.

        A failure after the question was stored ends with a stored ``failed`` answer and the
        error raised; a caller that stops reading (a disconnected client) leaves a ``cancelled``
        answer. The lease is released in every case.
        """
        turn, asked, history = await self._begin(principal, conversation_id, question, model)
        yield asked
        finished = False
        try:
            result: RagResult | None = None
            async with aclosing(
                self.rag.query_stream(
                    principal,
                    RagQuery(question=question, limit=limit, model=model, history=history),
                    request_id=request_id,
                )
            ) as items:
                async for item in items:
                    if isinstance(item, str):
                        yield item
                    else:
                        result = item
            assert result is not None  # noqa: S101 - the stream always ends with the result
            answer = await self._finish(
                principal, conversation_id, turn, status=result.answer.status,
                content=result.answer.text or "", reason=result.answer.reason, result=result,
            )  # fmt: skip
            finished = True
            yield Turn(asked, answer, result)
        except (GatewayError, RagError) as exc:
            finished = True
            await self._abandon(principal, conversation_id, turn, status="failed", reason=exc.code)
            raise
        finally:
            if not finished:
                await asyncio.shield(
                    self._abandon(
                        principal, conversation_id, turn, status="cancelled", reason="cancelled"
                    )
                )


def created_at_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
