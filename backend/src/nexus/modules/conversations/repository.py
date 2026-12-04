"""Conversation storage (migration 0022). Every statement runs in the caller's tenant and user
context; row-level security confines it to the caller's own conversations, and each query also
filters on ``nexus_ctx_tenant()`` explicitly (ADR-0011)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nexus.core.tenancy import AsyncSession

_INSERT = text(
    "INSERT INTO conversations (id, tenant_id, user_id, title) "
    "VALUES (:id, nexus_ctx_tenant(), nexus_ctx_user(), :title) "
    "RETURNING id, title, created_at, updated_at"
)
_LIST = text(
    "SELECT id, title, created_at, updated_at FROM conversations "
    "WHERE tenant_id = nexus_ctx_tenant() AND deleted_at IS NULL "
    "AND (CAST(:after_time AS timestamptz) IS NULL "
    "     OR (updated_at, id) < (CAST(:after_time AS timestamptz), CAST(:after_id AS uuid))) "
    "ORDER BY updated_at DESC, id DESC LIMIT :limit"
)
_GET = text(
    "SELECT id, title, created_at, updated_at, turn_id, turn_expires_at FROM conversations "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND deleted_at IS NULL"
)
_RENAME = text(
    "UPDATE conversations SET title = :title WHERE tenant_id = nexus_ctx_tenant() AND id = :id "
    "AND deleted_at IS NULL RETURNING id, title, created_at, updated_at"
)
_DELETE = text(
    "UPDATE conversations SET deleted_at = now() WHERE tenant_id = nexus_ctx_tenant() "
    "AND id = :id AND deleted_at IS NULL"
)
_START_TURN = text(
    "UPDATE conversations SET turn_id = :turn, "
    "turn_expires_at = clock_timestamp() + make_interval(secs => :lease) "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND deleted_at IS NULL"
)
_END_TURN = text(
    "UPDATE conversations SET turn_id = NULL, turn_expires_at = NULL "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND turn_id = :turn "
    "AND deleted_at IS NULL"
)
_TOUCH = text(
    "UPDATE conversations SET updated_at = now() "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id AND deleted_at IS NULL"
)
_MESSAGES = text(
    "SELECT id, seq, role, content, status, reason, model_alias, citations, unsupported, "
    "created_at FROM conversation_messages "
    "WHERE tenant_id = nexus_ctx_tenant() AND conversation_id = :id ORDER BY seq"
)
_ADD = text(
    "INSERT INTO conversation_messages (id, tenant_id, conversation_id, role, content, status, "
    "reason, model_alias, usage_event_id, citations, unsupported, turn_id) VALUES (:id, "
    "nexus_ctx_tenant(), :conversation_id, :role, :content, :status, :reason, :model_alias, "
    ":usage_event_id, CAST(:citations AS jsonb), CAST(:unsupported AS jsonb), :turn_id) "
    "RETURNING id, seq, role, content, status, reason, model_alias, citations, unsupported, "
    "created_at"
)


@dataclass(frozen=True, slots=True)
class ConversationRow:
    id: uuid.UUID
    title: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MessageRow:
    id: uuid.UUID
    seq: int
    role: str
    content: str
    status: str | None
    reason: str | None
    model_alias: str | None
    citations: list[dict[str, Any]]
    unsupported: list[str]
    created_at: datetime


class TurnInProgress(Exception):  # noqa: N818 - a refusal, not an error
    """Another answer holds this conversation's turn lease."""


def _conversation(row: Any) -> ConversationRow:
    return ConversationRow(row.id, row.title, row.created_at, row.updated_at)


def _message(row: Any) -> MessageRow:
    citations = row.citations if isinstance(row.citations, list) else json.loads(row.citations)
    unsupported = (
        row.unsupported if isinstance(row.unsupported, list) else json.loads(row.unsupported)
    )
    return MessageRow(
        row.id, row.seq, row.role, row.content, row.status, row.reason, row.model_alias,
        citations, unsupported, row.created_at,
    )  # fmt: skip


async def create(session: AsyncSession, conversation_id: uuid.UUID, title: str) -> ConversationRow:
    row = (await session.execute(_INSERT, {"id": conversation_id, "title": title})).one()
    return _conversation(row)


async def list_page(
    session: AsyncSession, *, limit: int, after: tuple[datetime, uuid.UUID] | None
) -> list[ConversationRow]:
    params = {
        "limit": limit,
        "after_time": after[0] if after else None,
        "after_id": after[1] if after else None,
    }
    return [_conversation(r) for r in (await session.execute(_LIST, params)).all()]


async def get(session: AsyncSession, conversation_id: uuid.UUID) -> ConversationRow | None:
    row = (await session.execute(_GET, {"id": conversation_id})).one_or_none()
    return _conversation(row) if row is not None else None


async def rename(
    session: AsyncSession, conversation_id: uuid.UUID, title: str
) -> ConversationRow | None:
    row = (await session.execute(_RENAME, {"id": conversation_id, "title": title})).one_or_none()
    return _conversation(row) if row is not None else None


async def soft_delete(session: AsyncSession, conversation_id: uuid.UUID) -> bool:
    result: Any = await session.execute(_DELETE, {"id": conversation_id})
    return bool(result.rowcount)


async def start_turn(
    session: AsyncSession, conversation_id: uuid.UUID, turn_id: uuid.UUID, *, lease_seconds: int
) -> bool:
    """Take the turn lease. False: the conversation is gone. Raises TurnInProgress when held."""
    try:
        async with session.begin_nested():
            result: Any = await session.execute(
                _START_TURN, {"id": conversation_id, "turn": turn_id, "lease": lease_seconds}
            )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise TurnInProgress() from None
        raise
    return bool(result.rowcount)


async def end_turn(session: AsyncSession, conversation_id: uuid.UUID, turn_id: uuid.UUID) -> None:
    await session.execute(_END_TURN, {"id": conversation_id, "turn": turn_id})


async def touch(session: AsyncSession, conversation_id: uuid.UUID) -> None:
    await session.execute(_TOUCH, {"id": conversation_id})


async def messages(session: AsyncSession, conversation_id: uuid.UUID) -> list[MessageRow]:
    return [_message(r) for r in (await session.execute(_MESSAGES, {"id": conversation_id})).all()]


async def add_message(
    session: AsyncSession,
    conversation_id: uuid.UUID,
    *,
    role: str,
    content: str,
    turn_id: uuid.UUID,
    status: str | None = None,
    reason: str | None = None,
    model_alias: str | None = None,
    usage_event_id: uuid.UUID | None = None,
    citations: Sequence[dict[str, Any]] = (),
    unsupported: Sequence[str] = (),
) -> MessageRow:
    row = (
        await session.execute(
            _ADD,
            {
                "id": uuid.uuid4(),
                "conversation_id": conversation_id,
                "role": role,
                "content": content,
                "status": status,
                "reason": reason,
                "model_alias": model_alias,
                "usage_event_id": usage_event_id,
                "citations": json.dumps(list(citations)),
                "unsupported": json.dumps(list(unsupported)),
                "turn_id": turn_id,
            },
        )
    ).one()
    return _message(row)
