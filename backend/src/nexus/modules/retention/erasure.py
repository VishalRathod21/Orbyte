"""Erasure of a person (Milestone 4.1): pseudonymisation, not row deletion.

Audit rows, approvals, documents and agent runs point at user ids; deleting the ``users`` row would
break them (and the audit trail's integrity). Erasure therefore:

1. refuses while the user is an active member of any workspace. Remove them first through the normal
   member removal, which revokes their sessions and API keys and cancels their agent runs, audited;
2. writes the erasure intent to the independent deletion ledger and reads it back (final
   follow-up: nothing is erased before the ledger holds it; the database refuses otherwise);
3. deletes the user's own conversations in every workspace they belonged to (legal holds refuse);
4. pseudonymises the ``users`` row: the id stays; the e-mail becomes
   ``erased-<id>@erased.invalid``; name, password hash and status are cleared and disabled;
5. records both in the purge log and the audit log (ids only).

Workspace records the user created (documents, agent runs, evaluations) stay under their own
retention: they belong to the workspace, and are attributed to the now-anonymous id.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy.exc import DBAPIError

from nexus.core.purge_db import PurgeDatabase, platform_context, purge_context
from nexus.modules.retention import repository as repo
from nexus.modules.retention.intents import IntentLedger, LedgerStore

_REFUSALS: Final = {"NXR02": "legal_hold", "NXR04": "not_erasable"}


class ErasureRefusedError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _refusal(exc: DBAPIError) -> ErasureRefusedError | None:
    code = _REFUSALS.get(str(getattr(exc.orig, "sqlstate", "") or ""))
    if code is None:
        return None
    message = str(getattr(exc.orig, "args", [""])[0] if getattr(exc.orig, "args", None) else "")
    return ErasureRefusedError(code, message.splitlines()[0] if message else "")


class UserEraser:
    def __init__(self, db: PurgeDatabase, *, ledger: LedgerStore, process: str) -> None:
        self.db = db
        self.process = process
        self.intents = IntentLedger(ledger)

    async def erase(self, user_id: uuid.UUID) -> dict[str, Any]:
        await self.db.verify()
        async with self.db.scoped(platform_context()) as session:
            memberships = await repo.user_tenants(session, user_id)
        if any(active for _, active in memberships):
            raise ErasureRefusedError("active_membership", "remove the user from every workspace")
        conversations: dict[str, int] = {}
        try:
            async with self.db.scoped(platform_context()) as session:
                intent = await self.intents.open(session, "user", user_id)
            if intent is None:  # unreachable: a user intent is always opened or refused
                raise ErasureRefusedError("not_erasable")
            for tenant_id, _ in memberships:
                async with self.db.scoped(purge_context(tenant_id)) as session:
                    conversations[str(tenant_id)] = await repo.purge_user_conversations(
                        session, intent.id, user_id, self.process
                    )
            async with self.db.scoped(platform_context()) as session:
                status = await repo.pseudonymise_user(session, intent.id, user_id, self.process)
        except DBAPIError as exc:
            refused = _refusal(exc)
            if refused is not None:
                raise refused from None
            raise
        return {"status": status, "conversations_purged": conversations}
