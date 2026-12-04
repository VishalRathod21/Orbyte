"""Tenant context: the ONLY sanctioned way for application code to touch the database.

Design (plan §18.2-18.3, ADR-0011):

* ``TenantDatabase.scoped(ctx)`` opens a read-write transaction and sets ``app.tenant_id`` /
  ``app.user_id`` via ``set_config(name, $value, true)``: bind parameters, transaction-local, so the
  context resets at COMMIT/ROLLBACK and can never leak through the connection pool.
* ``TenantDatabase.preauth(lookup)`` opens a READ ONLY transaction that sets exactly one
  ``app.preauth_*`` capability setting. PostgreSQL rejects any write inside it, and the matching
  RLS clauses are inert whenever an authenticated context is present.
* A ``before_cursor_execute`` guard raises :class:`UnscopedDatabaseAccessError` for any statement
  on a connection that is not inside one of these scopes (e.g. code that bypassed this module).
  The marker lives on the pooled connection record and is cleared on check-in.

RLS remains the last line of defence: without context, helper functions return NULL, so queries
see zero rows and writes fail their WITH CHECK.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

__all__ = [
    "PURPOSE_ACTORS",
    "ActorType",
    "AsyncSession",
    "AuditOnlyCapability",
    "InvalidPreauthValueError",
    "PreauthLookup",
    "PreauthSetting",
    "SystemPurpose",
    "TenantContext",
    "TenantDatabase",
    "UnscopedDatabaseAccessError",
    "VerifiedCredential",
]

SCOPE_KEY: Final = "nexus_db_scope"
_PROBE_STATEMENT: Final = "SELECT 1"
_MAX_EMAIL_LENGTH: Final = 320
_API_KEY_PREFIX_RE: Final = re.compile(r"^[A-Za-z0-9]{12}$")
_SHA256_BYTES: Final = 32


class UnscopedDatabaseAccessError(RuntimeError):
    """A statement ran outside ``scoped()`` / ``preauth()``: a tenant-context bypass."""


class InvalidPreauthValueError(ValueError):
    """A pre-auth lookup value is malformed. Callers treat this as a failed authentication."""


class ActorType(StrEnum):
    USER = "user"
    API_KEY = "api_key"
    TASK = "task"
    OPERATOR = "operator"
    SYSTEM = "system"


class _Scope(StrEnum):
    TENANT = "tenant"
    PREAUTH = "preauth"
    PROBE = "probe"
    AUDIT_ONLY = "audit_only"


# Tenant-less audit writes (approved 2026-11-21): the guard allows only INSERTs into audit_log.
_AUDIT_INSERT_RE: Final = re.compile(r"^\s*INSERT\s+INTO\s+(?:public\.)?audit_log\s*\(", re.I)


class SystemPurpose(StrEnum):
    """The approved internal operations that may run in an elevated (actorless) context.

    Elevated = ``ActorType.SYSTEM`` / ``TASK`` / ``OPERATOR``: no user actor in ``app.user_id``.
    Every such context must name one of these purposes, so elevated code paths are explicit and
    greppable. Adding a member requires a security review (ADR-0015).

    This is the application-side boundary. The database enforces its own one independently
    (migration 0007): an actorless runtime transaction can never create, re-role or remove a
    membership, and can never assign a role to an invitation or API key.
    """

    AUTH_REFRESH = "auth.refresh"  # rotate a refresh token / revoke its session on reuse
    AUTH_LOGOUT = "auth.logout"  # revoke the session behind a presented refresh token
    AUTH_CSRF_FAILURE_AUDIT = "auth.csrf_failure_audit"  # audit row for a rejected CSRF check
    # Step 8 (ADR-0018):
    TASK_TENANT_DIAGNOSTIC = "task.tenant_diagnostic"  # read-only tenant task (reference task)
    OPERATOR_SESSION_REVOCATION = "operator.session_revocation"  # `nexus sessions revoke-all`
    # G2.2 (ADR-0025): index and de-index one tenant's documents (chunks, ingestion status,
    # vectors). Tenant-confined by RLS like every task context; holds no user.
    TASK_DOCUMENT_INGESTION = "task.document_ingestion"
    # G3.5 follow-up (ADR-0040): the shadow judge. Reads one ready document's stored chunks, asks
    # a LOCAL standard-tier model (through the gateway's system path) whether candidate sentences
    # look like instructions to an AI reader, and appends one counts-only verdict row. It can
    # never change a document, its trust level or anything a user sees.
    TASK_SECURITY_SCREENING = "task.security_screening"
    # Phase 5 (ADR-0044): execute one agent run that a member started. Reads the tenant's
    # document chunks for retrieval, calls a LOCAL standard-tier model through the gateway's
    # system path, and writes only that run's status, checkpoint and events.
    TASK_AGENT_RUN = "task.agent_run"
    # Phase 8 (ADR-0047): answer and score one evaluation dataset of the tenant: reads chunks
    # for retrieval, calls a LOCAL standard-tier model through the gateway's system path,
    # writes only that run's status and results.
    TASK_EVALUATION = "task.evaluation"
    # Milestone 4.1: the retention sweep and purges. Runs ONLY on the purge role's engine
    # (nexus_purge, which can do nothing but call the retention functions of migration 0028);
    # a workspace context per workspace, or the platform context (the nil tenant id) for
    # tenant-less audit rows and user erasure.
    TASK_RETENTION_PURGE = "task.retention_purge"
    # Milestone 5: the durable schedule and the task reconciler's cross-workspace scan. The
    # platform context only (nil tenant id, no user, so RLS shows no workspace data); it can only
    # call the migration-0029 functions, which return ids and states, never content.
    SYSTEM_DISPATCH = "system.dispatch"
    # Milestone 5: the reconciler's decision for one stranded task, in that task's workspace:
    # claim the recovery row, and on retry exhaustion the terminal transition (run cancelled or
    # failed, ingestion failed, an unresolved tool call recorded ``unknown``) with its event and
    # audit record. It never sends a tool call and never touches a decided approval.
    TASK_RECOVERY = "task.recovery"


_ELEVATED_ACTORS: Final = frozenset({ActorType.SYSTEM, ActorType.TASK, ActorType.OPERATOR})

# Each purpose belongs to exactly one elevated actor type (ADR-0018): a task can't run under an
# auth purpose, and request-handling code can't borrow a task or operator purpose.
PURPOSE_ACTORS: Final[dict[SystemPurpose, ActorType]] = {
    SystemPurpose.AUTH_REFRESH: ActorType.SYSTEM,
    SystemPurpose.AUTH_LOGOUT: ActorType.SYSTEM,
    SystemPurpose.AUTH_CSRF_FAILURE_AUDIT: ActorType.SYSTEM,
    SystemPurpose.TASK_TENANT_DIAGNOSTIC: ActorType.TASK,
    SystemPurpose.OPERATOR_SESSION_REVOCATION: ActorType.OPERATOR,
    SystemPurpose.TASK_DOCUMENT_INGESTION: ActorType.TASK,
    SystemPurpose.TASK_SECURITY_SCREENING: ActorType.TASK,
    SystemPurpose.TASK_AGENT_RUN: ActorType.TASK,
    SystemPurpose.TASK_EVALUATION: ActorType.TASK,
    SystemPurpose.TASK_RETENTION_PURGE: ActorType.TASK,
    SystemPurpose.SYSTEM_DISPATCH: ActorType.SYSTEM,
    SystemPurpose.TASK_RECOVERY: ActorType.TASK,
}


@dataclass(frozen=True, slots=True)
class TenantContext:
    """Authenticated database context.

    * ``USER``: requires ``user_id``; no ``purpose``.
    * ``API_KEY``: no ``user_id`` (the key is the actor); no ``purpose``.
    * ``SYSTEM`` / ``TASK`` / ``OPERATOR`` (elevated): require a :class:`SystemPurpose` and never
      carry a ``user_id``, so an elevated context cannot act with someone else's authority.
    """

    tenant_id: uuid.UUID
    user_id: uuid.UUID | None = None
    actor_type: ActorType = ActorType.USER
    purpose: SystemPurpose | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, uuid.UUID):
            raise TypeError("tenant_id must be a uuid.UUID (never a raw client string)")
        if self.user_id is not None and not isinstance(self.user_id, uuid.UUID):
            raise TypeError("user_id must be a uuid.UUID or None")
        if not isinstance(self.actor_type, ActorType):
            raise TypeError("actor_type must be an ActorType")
        if self.actor_type is ActorType.USER and self.user_id is None:
            raise ValueError("a user context requires user_id")
        if self.actor_type is ActorType.API_KEY and self.user_id is not None:
            raise ValueError("an API-key context has no user_id")
        if self.actor_type in _ELEVATED_ACTORS:
            if not isinstance(self.purpose, SystemPurpose):
                raise ValueError("an elevated context requires an approved SystemPurpose")
            if self.user_id is not None:
                raise ValueError("an elevated context never carries a user_id")
            if PURPOSE_ACTORS.get(self.purpose) is not self.actor_type:
                raise ValueError(
                    f"purpose {self.purpose.value!r} is not valid for {self.actor_type}"
                )
        elif self.purpose is not None:
            raise ValueError("purpose applies to elevated (system/task/operator) contexts only")

    @property
    def is_elevated(self) -> bool:
        return self.actor_type in _ELEVATED_ACTORS


# ----------------------------------------------------------------------------- pre-auth lookups

_ISSUANCE_PROOF: Final = object()
_AUDIT_CAPABILITY_PROOF: Final = object()


class AuditOnlyCapability:
    """Permission to open the tenant-less audit-only scope.

    Issued only by ``nexus.core.audit_capability``, which import-linter allows only the audit
    module to import. Callers elsewhere cannot construct one.
    """

    __slots__ = ()

    def __init__(self, *, _proof: object = None) -> None:
        if _proof is not _AUDIT_CAPABILITY_PROOF:
            raise PermissionError("AuditOnlyCapability can only be issued to the audit module")


def _issue_audit_capability() -> AuditOnlyCapability:
    """INTERNAL: used by ``nexus.core.audit_capability`` only."""
    return AuditOnlyCapability(_proof=_AUDIT_CAPABILITY_PROOF)


class VerifiedCredential:
    """Proof that a user's credential was verified (password or invitation token).

    Only verification code may construct it (via :func:`_issue_verified_credential`). It gates the
    one pre-auth lookup that lists a user's memberships, so that lookup cannot run on an
    unverified identity.
    """

    __slots__ = ("user_id",)

    def __init__(self, user_id: uuid.UUID, *, _proof: object = None) -> None:
        if _proof is not _ISSUANCE_PROOF:
            raise PermissionError("VerifiedCredential can only be issued by verification code")
        if not isinstance(user_id, uuid.UUID):
            raise TypeError("user_id must be a uuid.UUID")
        self.user_id = user_id

    def __repr__(self) -> str:
        return f"VerifiedCredential(user_id={self.user_id})"


def _issue_verified_credential(user_id: uuid.UUID) -> VerifiedCredential:
    """INTERNAL: call only after a successful password or invitation-token verification."""
    return VerifiedCredential(user_id, _proof=_ISSUANCE_PROOF)


class PreauthSetting(StrEnum):
    EMAIL = "email"
    USER_ID = "user_id"
    REFRESH_TOKEN_HASH = "refresh_token_hash"  # noqa: S105 - setting name, not a secret
    API_KEY_PREFIX = "api_key_prefix"
    INVITATION_TOKEN_HASH = "invitation_token_hash"  # noqa: S105 - setting name, not a secret

    @property
    def guc(self) -> str:
        return f"app.preauth_{self.value}"


@dataclass(frozen=True, slots=True)
class PreauthLookup:
    """One narrowly scoped pre-authentication lookup. Build via the named constructors only."""

    setting: PreauthSetting
    value: str

    def __repr__(self) -> str:  # values are credential-adjacent: don't render them
        return f"PreauthLookup(setting={self.setting.value}, value=<redacted>)"

    @classmethod
    def login_email(cls, email: str) -> PreauthLookup:
        normalized = email.strip().lower()
        if not normalized or len(normalized) > _MAX_EMAIL_LENGTH or "@" not in normalized:
            raise InvalidPreauthValueError("invalid email for login lookup")
        return cls(PreauthSetting.EMAIL, normalized)

    @classmethod
    def user_memberships(cls, credential: VerifiedCredential) -> PreauthLookup:
        if not isinstance(credential, VerifiedCredential):
            raise TypeError("membership lookup requires a VerifiedCredential")
        return cls(PreauthSetting.USER_ID, str(credential.user_id))

    @classmethod
    def refresh_token_hash(cls, digest: bytes) -> PreauthLookup:
        return cls(PreauthSetting.REFRESH_TOKEN_HASH, _sha256_hex(digest))

    @classmethod
    def invitation_token_hash(cls, digest: bytes) -> PreauthLookup:
        return cls(PreauthSetting.INVITATION_TOKEN_HASH, _sha256_hex(digest))

    @classmethod
    def api_key_prefix(cls, prefix: str) -> PreauthLookup:
        if not _API_KEY_PREFIX_RE.match(prefix):
            raise InvalidPreauthValueError("invalid API key prefix")
        return cls(PreauthSetting.API_KEY_PREFIX, prefix)


def _sha256_hex(digest: bytes) -> str:
    if not isinstance(digest, bytes) or len(digest) != _SHA256_BYTES:
        raise InvalidPreauthValueError("expected a 32-byte SHA-256 digest")
    return digest.hex()


# ----------------------------------------------------------------------------- database gateway

_SET_TENANT_CONTEXT = text(
    "SELECT set_config('app.tenant_id', :tenant_id, true), "
    "set_config('app.user_id', :user_id, true)"
)
_SET_READ_ONLY = text("SET TRANSACTION READ ONLY")


def _guard_statement(  # noqa: PLR0917 - signature fixed by SQLAlchemy's event API
    conn: Connection,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: Any,
    executemany: bool,
) -> None:
    scope = conn.info.get(SCOPE_KEY)
    if scope is None:
        raise UnscopedDatabaseAccessError(
            "database access outside TenantDatabase.scoped()/preauth(); "
            "all application queries must run in a tenant or pre-auth scope"
        )
    if scope == _Scope.PROBE and statement.strip() != _PROBE_STATEMENT:
        raise UnscopedDatabaseAccessError("infrastructure probe scope only allows SELECT 1")
    if scope == _Scope.AUDIT_ONLY and (not _AUDIT_INSERT_RE.match(statement) or ";" in statement):
        raise UnscopedDatabaseAccessError("audit-only scope only allows INSERT INTO audit_log")


def _clear_scope(dbapi_connection: Any, connection_record: Any) -> None:
    connection_record.info.pop(SCOPE_KEY, None)


def _clear_scope_on_reset(dbapi_connection: Any, connection_record: Any, reset_state: Any) -> None:
    connection_record.info.pop(SCOPE_KEY, None)


class TenantDatabase:
    """Owns the runtime engine's session factory and enforces scoping on it."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        sync_engine = engine.sync_engine
        if not event.contains(sync_engine, "before_cursor_execute", _guard_statement):
            event.listen(sync_engine, "before_cursor_execute", _guard_statement)
            # The scope marker lives on the pooled connection record: clear it whenever the
            # connection goes back to the pool (commit, rollback, error, or close).
            event.listen(sync_engine.pool, "checkin", _clear_scope)
            event.listen(sync_engine.pool, "reset", _clear_scope_on_reset)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @asynccontextmanager
    async def _transaction(self, scope: _Scope) -> AsyncIterator[AsyncSession]:
        async with self._sessions() as session, session.begin():
            connection = await session.connection()
            connection.info[SCOPE_KEY] = scope
            yield session

    @asynccontextmanager
    async def scoped(self, ctx: TenantContext) -> AsyncIterator[AsyncSession]:
        """Read-write transaction bound to ``ctx``. Commits on success, rolls back on error."""
        if not isinstance(ctx, TenantContext):
            raise TypeError("scoped() requires a TenantContext")
        async with self._transaction(_Scope.TENANT) as session:
            await session.execute(
                _SET_TENANT_CONTEXT,
                {
                    "tenant_id": str(ctx.tenant_id),
                    "user_id": str(ctx.user_id) if ctx.user_id else "",
                },
            )
            yield session

    @asynccontextmanager
    async def preauth(self, lookup: PreauthLookup) -> AsyncIterator[AsyncSession]:
        """READ ONLY transaction exposing exactly one pre-auth capability setting."""
        if not isinstance(lookup, PreauthLookup):
            raise TypeError("preauth() requires a PreauthLookup")
        async with self._transaction(_Scope.PREAUTH) as session:
            await session.execute(_SET_READ_ONLY)  # must precede any other statement
            await session.execute(
                text("SELECT set_config(:name, :value, true)"),
                {"name": lookup.setting.guc, "value": lookup.value},
            )
            yield session

    @asynccontextmanager
    async def audit_only(self, capability: AuditOnlyCapability) -> AsyncIterator[AsyncSession]:
        """Read-write transaction with NO tenant, user or pre-auth context, for tenant-less audit
        events (e.g. failed login for an unknown email). Two independent limits apply:

        * the runtime guard allows only ``INSERT INTO audit_log`` statements;
        * with no context, RLS lets nexus_app insert only ``tenant_id IS NULL`` audit rows, and
          every tenant table returns zero rows and rejects writes.
        """
        if not isinstance(capability, AuditOnlyCapability):
            raise TypeError("audit_only() requires an AuditOnlyCapability")
        async with self._transaction(_Scope.AUDIT_ONLY) as session:
            yield session

    async def probe(self) -> None:
        """Infrastructure liveness of the database (``SELECT 1`` only; used by /readyz)."""
        async with self._transaction(_Scope.PROBE) as session:
            await session.execute(text(_PROBE_STATEMENT))
