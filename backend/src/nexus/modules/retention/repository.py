"""Calls to the retention functions of migration 0028 (purge role only).

Every function re-checks the tenant context, eligibility (database clock) and legal holds itself;
these wrappers only marshal arguments. None of them takes a "now".
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text

from nexus.core.tenancy import AsyncSession

_TENANTS = text("SELECT tenant_id FROM nexus_retention_tenants() AS tenant_id")
_POLICY = text("SELECT nexus_retention_policy()")
_REPORT = text("SELECT nexus_retention_report()")
_SCHEDULE_MISSING = text("SELECT nexus_retention_schedule_missing(:limit)")
_DUE = text("SELECT document_id FROM nexus_retention_due_documents(:limit)")
_CLAIM = text("SELECT nexus_retention_claim_document(:id)")
_STEP = text("SELECT nexus_retention_record_document_step(:id, :step)")
_FAIL = text("SELECT nexus_retention_fail_document(:id, :error)")
_FINISH = text("SELECT nexus_retention_finish_document(:id, :process, CAST(:details AS jsonb))")
_CONVERSATIONS = text("SELECT nexus_retention_purge_conversations(:intent, :limit, :process)")
_RUNS = text("SELECT nexus_retention_purge_agent_runs(:intent, :limit, :process)")
_EVAL = text("SELECT nexus_retention_redact_eval_answers(:intent, :limit, :process)")
_AUDIT = text("SELECT nexus_retention_purge_audit(:intent, :limit, :process)")
_INTENT_OPEN = text("SELECT nexus_retention_intent_open(:cls, :record)")
_INTENT_DURABLE = text("SELECT nexus_retention_intent_durable(:id)")
_INTENT_RESTORE = text(
    "SELECT nexus_retention_intent_restore(:id, :cls, :record, CAST(:payload AS jsonb))"
)
_FAILED_LOGINS = text("SELECT id, email FROM nexus_retention_failed_login_batch(:limit)")
_PSEUDONYMISE = text(
    "SELECT nexus_retention_pseudonymise_failed_logins("
    "CAST(:ids AS uuid[]), CAST(:hashes AS text[]), :process)"
)
_OUTBOX_CLAIM = text(
    "SELECT id, tenant_id, kind, record_id, at, data FROM nexus_retention_outbox_claim(:limit)"
)
_OUTBOX_DONE = text("SELECT nexus_retention_outbox_done(CAST(:ids AS bigint[]))")
_REAPPLY_KEY = text("SELECT nexus_retention_reapply_api_key_revocation(:id)")
_REVOKE_SESSIONS = text("SELECT nexus_retention_revoke_sessions()")
_REAPPLY_DELETION = text(
    "SELECT nexus_retention_reapply_document_deletion("
    ":id, :deleted_at, :by_type, :by_user, :by_key, :eligible_at)"
)
_REAPPLY_PURGE = text("SELECT nexus_retention_reapply_document_purge(:id)")
_REAPPLY_CONVERSATION = text("SELECT nexus_retention_reapply_conversation_deletion(:id)")
_USER_TENANTS = text("SELECT tenant_id, active FROM nexus_retention_user_tenants(:user)")
_USER_CONVERSATIONS = text(
    "SELECT nexus_retention_purge_user_conversations(:intent, :user, :process)"
)
_PSEUDONYMISE_USER = text("SELECT nexus_retention_pseudonymise_user(:intent, :user, :process)")


@dataclass(frozen=True, slots=True)
class Claim:
    status: str
    storage_key: str | None = None
    vectors_done: bool = False
    object_done: bool = False
    attempts: int = 0

    @property
    def claimed(self) -> bool:
        return self.status == "claimed"


@dataclass(frozen=True, slots=True)
class OutboxRow:
    id: int
    tenant_id: uuid.UUID | None
    kind: str
    record_id: uuid.UUID
    at: datetime
    data: dict[str, Any]


def _id(value: object) -> uuid.UUID:
    # asyncpg returns its own UUID type; normalise so ids compare and hash like uuid.UUID.
    return uuid.UUID(str(value))


async def tenants(session: AsyncSession) -> list[uuid.UUID]:
    # (not ``row.t``: SQLAlchemy's Row.t is the row as a tuple)
    return [_id(row.tenant_id) for row in await session.execute(_TENANTS)]


async def policy(session: AsyncSession) -> dict[str, Any]:
    return dict((await session.execute(_POLICY)).scalar_one())


async def report(session: AsyncSession) -> dict[str, Any]:
    return dict((await session.execute(_REPORT)).scalar_one())


async def schedule_missing(session: AsyncSession, limit: int) -> int:
    return int((await session.execute(_SCHEDULE_MISSING, {"limit": limit})).scalar_one())


async def due_documents(session: AsyncSession, limit: int) -> list[uuid.UUID]:
    return [_id(row.document_id) for row in await session.execute(_DUE, {"limit": limit})]


async def claim_document(session: AsyncSession, document_id: uuid.UUID) -> Claim:
    data = dict((await session.execute(_CLAIM, {"id": document_id})).scalar_one())
    return Claim(
        status=str(data["status"]),
        storage_key=data.get("storage_key"),
        vectors_done=bool(data.get("vectors_done", False)),
        object_done=bool(data.get("object_done", False)),
        attempts=int(data.get("attempts", 0)),
    )


async def record_step(session: AsyncSession, document_id: uuid.UUID, step: str) -> None:
    await session.execute(_STEP, {"id": document_id, "step": step})


async def fail_document(session: AsyncSession, document_id: uuid.UUID, error: str) -> None:
    await session.execute(_FAIL, {"id": document_id, "error": error})


async def finish_document(
    session: AsyncSession, document_id: uuid.UUID, process: str, details: dict[str, Any]
) -> dict[str, Any]:
    result = await session.execute(
        _FINISH, {"id": document_id, "process": process, "details": json.dumps(details)}
    )
    return dict(result.scalar_one())


async def intent_open(
    session: AsyncSession, data_class: str, record_id: uuid.UUID | None
) -> dict[str, Any]:
    params = {"cls": data_class, "record": record_id}
    return dict((await session.execute(_INTENT_OPEN, params)).scalar_one())


async def intent_durable(session: AsyncSession, intent_id: uuid.UUID) -> None:
    await session.execute(_INTENT_DURABLE, {"id": intent_id})


async def intent_restore(
    session: AsyncSession, intent_id: uuid.UUID, data_class: str, payload: dict[str, Any]
) -> str:
    params = {"id": intent_id, "cls": data_class, "record": None, "payload": json.dumps(payload)}
    return str((await session.execute(_INTENT_RESTORE, params)).scalar_one())


async def _batch(
    session: AsyncSession, query: Any, intent: uuid.UUID, limit: int, process: str
) -> int:
    params = {"intent": intent, "limit": limit, "process": process}
    return int((await session.execute(query, params)).scalar_one())


async def purge_conversations(
    session: AsyncSession, intent: uuid.UUID, limit: int, process: str
) -> int:
    return await _batch(session, _CONVERSATIONS, intent, limit, process)


async def purge_agent_runs(
    session: AsyncSession, intent: uuid.UUID, limit: int, process: str
) -> int:
    return await _batch(session, _RUNS, intent, limit, process)


async def redact_eval_answers(
    session: AsyncSession, intent: uuid.UUID, limit: int, process: str
) -> int:
    return await _batch(session, _EVAL, intent, limit, process)


async def purge_audit(session: AsyncSession, intent: uuid.UUID, limit: int, process: str) -> int:
    return await _batch(session, _AUDIT, intent, limit, process)


async def failed_login_batch(
    session: AsyncSession, limit: int
) -> list[tuple[uuid.UUID, str | None]]:
    return [(row.id, row.email) for row in await session.execute(_FAILED_LOGINS, {"limit": limit})]


async def pseudonymise_failed_logins(
    session: AsyncSession,
    rows: Sequence[tuple[uuid.UUID, str | None]],
    process: str,
) -> int:
    """``(audit id, keyed hash)``; the hash is None for rows that only need their domain gone."""
    if not rows:
        return 0
    params = {"ids": [str(r[0]) for r in rows], "hashes": [r[1] for r in rows], "process": process}
    return int((await session.execute(_PSEUDONYMISE, params)).scalar_one())


async def outbox_claim(session: AsyncSession, limit: int) -> list[OutboxRow]:
    rows = await session.execute(_OUTBOX_CLAIM, {"limit": limit})
    return [
        OutboxRow(int(r.id), _id(r.tenant_id) if r.tenant_id else None, r.kind,
                  _id(r.record_id), r.at, dict(r.data))
        for r in rows
    ]  # fmt: skip


async def outbox_done(session: AsyncSession, ids: Sequence[int]) -> int:
    return int((await session.execute(_OUTBOX_DONE, {"ids": list(ids)})).scalar_one())


async def reapply_api_key_revocation(session: AsyncSession, key_id: uuid.UUID) -> str:
    return str((await session.execute(_REAPPLY_KEY, {"id": key_id})).scalar_one())


async def revoke_sessions(session: AsyncSession) -> int:
    return int((await session.execute(_REVOKE_SESSIONS)).scalar_one())


async def reapply_document_deletion(
    session: AsyncSession,
    document_id: uuid.UUID,
    *,
    deleted_at: datetime,
    by_type: str | None,
    by_user: uuid.UUID | None,
    by_key: uuid.UUID | None,
    eligible_at: datetime | None,
) -> str:
    params = {
        "id": document_id, "deleted_at": deleted_at, "by_type": by_type, "by_user": by_user,
        "by_key": by_key, "eligible_at": eligible_at,
    }  # fmt: skip
    return str((await session.execute(_REAPPLY_DELETION, params)).scalar_one())


async def reapply_document_purge(session: AsyncSession, document_id: uuid.UUID) -> str:
    return str((await session.execute(_REAPPLY_PURGE, {"id": document_id})).scalar_one())


async def reapply_conversation_deletion(session: AsyncSession, conversation_id: uuid.UUID) -> str:
    return str((await session.execute(_REAPPLY_CONVERSATION, {"id": conversation_id})).scalar_one())


async def user_tenants(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[uuid.UUID, bool]]:
    return [
        (r.tenant_id, bool(r.active))
        for r in await session.execute(_USER_TENANTS, {"user": user_id})
    ]


async def purge_user_conversations(
    session: AsyncSession, intent: uuid.UUID, user_id: uuid.UUID, process: str
) -> int:
    params = {"intent": intent, "user": user_id, "process": process}
    return int((await session.execute(_USER_CONVERSATIONS, params)).scalar_one())


async def pseudonymise_user(
    session: AsyncSession, intent: uuid.UUID, user_id: uuid.UUID, process: str
) -> str:
    params = {"intent": intent, "user": user_id, "process": process}
    return str(dict((await session.execute(_PSEUDONYMISE_USER, params)).scalar_one())["status"])
