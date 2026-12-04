"""Tenant-aware Celery tasks: ``@tenant_task`` and ``enqueue_tenant_task`` (ADR-0018).

A tenant task runs **only** inside its tenant's database context, under an explicit, reviewed task
purpose, and never as a user:

* **Enqueue boundary.** ``enqueue_tenant_task(task, principal, ...)`` takes the tenant id from the
  server-resolved :class:`Principal` (never from caller input). It checks the task's declared
  ``enqueue_permission`` with the same ``authorize()`` policy the API uses, and refuses payload
  keys that could carry identity or context (``tenant_id``, ``user_id``, ``purpose``, ...).
* **Execution boundary.** The wrapper trusts nothing in the message:

  - keyword arguments only, and ``tenant_id`` must be a canonical, non-nil UUID string. Both
    are checked **before any database access**;
  - the tenant must exist and be active. Only then is the rest of the message checked
    (reserved keys, idempotency key), so such a rejection is audited in that real tenant;
  - every database transaction is a fresh ``TenantDatabase.scoped`` with
    ``TenantContext(tenant, actor_type=TASK, purpose=<declared>)``. A task context has no
    ``app.user_id``, so RLS confines it to the tenant and migrations 0007/0009 refuse it any
    membership, role-assignment or invitation change;
  - each transaction first re-checks that the tenant exists and is active. An unknown tenant id
    and a suspended tenant both fail closed.
* **Failures.**

  - *Rejections* (bad payload, unknown or inactive tenant) are final: the message is rejected
    without requeue and lands in ``dlq.<queue>``. They are audited in an independent
    transaction (tenant-less if the tenant can't be attributed) and never retried;
  - *transient* errors (lost database/Redis connections, :class:`TransientTaskError`) are
    retried with exponential backoff up to ``max_retries``. Every attempt re-validates from
    scratch: no context or state survives between attempts;
  - anything else fails the task (acknowledged; not redelivered).
* **Duplicate delivery.** RabbitMQ delivers at least once (``acks_late``), so task bodies must be
  idempotent (plan §2.3). With an ``idempotency_key``, the framework adds a per-tenant Redis lock
  (no concurrent duplicates) and a completion marker. A later duplicate returns the recorded
  result without running the body again. Redis being unavailable is transient: retry, never run
  unguarded.
* **Leased locks (F1 fix).** For tasks registered with ``leased=True`` (agent runs, approval
  resumes, evaluations) the lock is a short lease (``NEXUS_TASK_LOCK_LEASE_SECONDS``) that the
  owner renews (compare-and-extend on its own token) every lease/4 while the body runs:

  - a crashed worker stops renewing, so its lock expires within one lease. The redelivered
    message waits for that (:class:`LockBusy`, retried after the lock's remaining TTL, with its
    own budget of ``ceil(lock_ttl_seconds / lease) + 1`` waits), then takes the lock and the body
    resumes the work. Nothing ever deletes or overwrites another owner's token: a live owner's
    lock is never taken over;
  - fencing: an owner that cannot renew for lease/2 (token gone, Redis unreachable) cancels its
    own body before the key can expire, so two deliveries never execute at once
    (:class:`LeaseLost`, retried like any transient error).

  ``lock_ttl_seconds`` then means the longest a delivery may legitimately hold the lock; it
  bounds how long a duplicate waits. Tasks without ``leased`` keep the fixed-TTL lock.
* **Context lifecycle.** Context lives only inside each transaction (transaction-local settings,
  cleared at COMMIT/ROLLBACK, scope marker cleared on pool check-in; ADR-0011), so a failed or
  retried task can't leak its tenant into the next task on the same pooled connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from celery import Celery, shared_task
from celery.exceptions import Reject
from celery.result import AsyncResult
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from nexus.core.async_runner import runner
from nexus.core.logging import bind_context, get_logger
from nexus.core.security.authorization import authorize
from nexus.core.security.permissions import ALL_PERMISSIONS
from nexus.core.security.principal import Principal
from nexus.core.tenancy import (
    PURPOSE_ACTORS,
    ActorType,
    AsyncSession,
    SystemPurpose,
    TenantContext,
    TenantDatabase,
)
from nexus.core.tracing import CELERY_HEADER, new_trace_id, task_headers, valid_trace_id
from nexus.modules.audit.service import AuditEvent, AuditService, RequestMeta
from nexus.tasks.base import worker_container

log = get_logger(__name__)

TASK_NAME_PREFIX: Final = "nexus.tenant."
TASK_PURPOSES: Final = frozenset(
    p
    for p, actor in PURPOSE_ACTORS.items()
    # Milestone 4.1: the retention purpose belongs to the purge role's engine only; a tenant task
    # (runtime role) may never declare it. Milestone 5: nor the reconciler's own purpose.
    if actor is ActorType.TASK
    and p not in (SystemPurpose.TASK_RETENTION_PURGE, SystemPurpose.TASK_RECOVERY)
)
# Keys that would let a payload smuggle identity or context. tenant_id/idempotency_key are
# framework arguments; everything else here is simply refused.
RESERVED_KEYS: Final = frozenset(
    {"tenant_id", "idempotency_key", "user_id", "actor", "actor_type", "actor_id", "purpose",
     "session_id", "membership_id", "role", "permissions"}
)  # fmt: skip
_PAYLOAD_KEY_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_IDEMPOTENCY_KEY_RE: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_RECORDED_RESULT: Final = 65536
# Tenant-task policies by task name. Celery's shared_task returns a lazy proxy that resolves per
# app, so the policy can't live on the task object; the name is the stable wire contract.
_SPECS: dict[str, TenantTaskSpec] = {}
_RELEASE_LOCK: Final = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
)
# Extend the lease only while the lock still holds this owner's token (ARGV[2]: milliseconds).
_RENEW_LOCK: Final = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) end return 0"
)


class TenantTaskRejected(Exception):  # noqa: N818 - domain vocabulary
    """Final refusal: never retried; the message goes to the dead-letter queue."""

    def __init__(self, reason: str, *, tenant_id: uuid.UUID | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.tenant_id = tenant_id


class TransientTaskError(Exception):
    """Raise from a task body (or internally) to request a retry with backoff."""


class LockBusy(TransientTaskError):  # noqa: N818 - a state, not an error
    """Another delivery holds a leased task's lock: retry once it may have expired (F1 fix)."""

    def __init__(self, *, retry_in: float, max_waits: int) -> None:
        super().__init__("another delivery of this task is running")
        self.retry_in = retry_in
        self.max_waits = max_waits


class LeaseLost(TransientTaskError):  # noqa: N818 - a state, not an error
    """This delivery could no longer prove it holds its lease; its body was stopped (F1 fix)."""


@dataclass(frozen=True, slots=True)
class TenantTaskSpec:
    name: str
    purpose: SystemPurpose
    enqueue_permission: str | None
    allow_api_key: bool
    max_retries: int
    retry_backoff_seconds: int
    idempotency_ttl_seconds: int
    lock_ttl_seconds: int
    leased: bool = False


@dataclass(frozen=True, slots=True)
class TenantTaskContext:
    """What a task body receives. There is deliberately no user, principal or raw session."""

    tenant_id: uuid.UUID
    task_name: str
    task_id: str
    attempt: int  # 0 on first delivery, +1 per retry
    purpose: SystemPurpose
    _db: TenantDatabase = field(repr=False)

    @property
    def database_context(self) -> TenantContext:
        return TenantContext(
            tenant_id=self.tenant_id, actor_type=ActorType.TASK, purpose=self.purpose
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """A fresh tenant-scoped transaction; the tenant is re-checked as active first."""
        async with self._db.scoped(self.database_context) as session:
            await _require_active_tenant(session, self.tenant_id)
            yield session


async def _require_active_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    row = (
        await session.execute(text("SELECT status FROM tenants WHERE id = nexus_ctx_tenant()"))
    ).first()
    if row is None:
        raise TenantTaskRejected("unknown_tenant")
    if row[0] != "active":
        raise TenantTaskRejected("tenant_inactive", tenant_id=tenant_id)


# ---------------------------------------------------------------------------- validation


def parse_tenant_id(value: object) -> uuid.UUID:
    """Canonical lowercase UUID string only (what ``str(uuid)`` produces), never nil."""
    if not isinstance(value, str):
        raise TenantTaskRejected("missing_or_invalid_tenant_id")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise TenantTaskRejected("missing_or_invalid_tenant_id") from None
    if str(parsed) != value or parsed.int == 0:
        raise TenantTaskRejected("missing_or_invalid_tenant_id")
    return parsed


def _check_payload(payload: Mapping[str, Any]) -> None:
    for key in payload:
        if key in RESERVED_KEYS or not _PAYLOAD_KEY_RE.match(key):
            raise TenantTaskRejected("reserved_or_invalid_payload_key")


def _check_idempotency_key(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _IDEMPOTENCY_KEY_RE.match(value):
        raise TenantTaskRejected("invalid_idempotency_key")
    return value


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, TransientTaskError | OperationalError | InterfaceError):
        return True
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    return isinstance(exc, RedisConnectionError | RedisTimeoutError | ConnectionError)


# ---------------------------------------------------------------------------- execution


async def _audit_rejection(
    db: TenantDatabase, spec: TenantTaskSpec, exc: TenantTaskRejected, task_id: str
) -> None:
    """Independent transaction (ADR-0013). Attributed to the tenant only when it exists."""
    audit = AuditService(db)
    event = AuditEvent(
        "task.rejected",
        "denied",
        "task",
        resource_type="task",
        resource_id=task_id[:128] or None,
        details={"task": spec.name, "reason": exc.reason},
    )
    if exc.tenant_id is not None:
        ctx = TenantContext(
            tenant_id=exc.tenant_id, actor_type=ActorType.TASK, purpose=spec.purpose
        )
        await audit.record_independent(ctx, event, RequestMeta())
    else:
        await audit.record_unattributed(event, RequestMeta())


async def _execute(
    spec: TenantTaskSpec,
    fn: Callable[..., Coroutine[Any, Any, Any]],
    *,
    task_id: str,
    attempt: int,
    kwargs: dict[str, Any],
    trace_id: str | None = None,
) -> Any:
    # Phase 4 (ADR-0043): the publishing request's trace id on every log line of this task.
    if trace_id is not None:
        bind_context(trace_id=trace_id, task=spec.name)
    container = await worker_container()
    try:
        # 1. Syntax only, before any database access: a canonical, non-nil tenant UUID.
        tenant_id = parse_tenant_id(kwargs.pop("tenant_id", None))
    except TenantTaskRejected as exc:
        await _audit_rejection(container.db, spec, exc, task_id)
        raise
    ctx = TenantTaskContext(tenant_id, spec.name, task_id, attempt, spec.purpose, container.db)
    try:
        # 2. The tenant must exist and be active (read in the task's own tenant context).
        async with ctx.transaction():
            pass
        # 3. The rest of the message; a rejection here is attributed to that (real) tenant.
        try:
            key = _check_idempotency_key(kwargs.pop("idempotency_key", None))
            _check_payload(kwargs)
        except TenantTaskRejected as exc:
            exc.tenant_id = tenant_id
            raise
        if key is None:
            return await fn(ctx, **kwargs)
        lease = container.settings.task_lock_lease_seconds if spec.leased else None
        return await _run_once(
            spec, ctx, key, container.redis, lambda: fn(ctx, **kwargs), lease_seconds=lease
        )
    except TenantTaskRejected as exc:
        # unknown_tenant stays tenant-less: there is no tenant to attribute it to.
        await _audit_rejection(container.db, spec, exc, task_id)
        raise


async def _run_once(
    spec: TenantTaskSpec,
    ctx: TenantTaskContext,
    key: str,
    redis: Any,
    body: Callable[[], Coroutine[Any, Any, Any]],
    *,
    lease_seconds: int | None = None,
) -> Any:
    """At most one concurrent run per (tenant, task, key); completed keys replay their result.

    ``lease_seconds`` (leased tasks): the lock is a renewed lease instead of a fixed TTL."""
    base = f"nexus:tt:{ctx.tenant_id}:{spec.name}:{key}"
    recorded = await redis.get(f"{base}:done")
    if recorded is not None:
        log.info("tenant_task_duplicate_skipped", task=spec.name, tenant_id=str(ctx.tenant_id))
        return json.loads(recorded)
    token = secrets.token_hex(16)
    lock = f"{base}:lock"
    if lease_seconds is None:
        if not await redis.set(lock, token, nx=True, ex=spec.lock_ttl_seconds):
            raise TransientTaskError("another delivery of this task is running")
    elif not await redis.set(lock, token, nx=True, ex=lease_seconds):
        remaining_ms = await redis.pttl(lock)
        # Retry when the holder's lease may have expired (a crashed holder renews no more);
        # capped at one lease so a long fixed TTL left by an older worker is polled, not slept.
        retry_in = min(max(remaining_ms, 0) / 1000, float(lease_seconds)) + 1.0
        log.info("tenant_task_lock_busy", task=spec.name, retry_in=round(retry_in, 1))
        raise LockBusy(
            retry_in=retry_in, max_waits=math.ceil(spec.lock_ttl_seconds / lease_seconds) + 1
        )
    try:
        if lease_seconds is None:
            result = await body()
        else:
            result = await _with_lease(redis, lock, token, lease_seconds, body, spec.name)
        encoded = json.dumps(result, default=str)
        if len(encoded) > _MAX_RECORDED_RESULT:
            encoded = "null"
        await redis.set(f"{base}:done", encoded, ex=spec.idempotency_ttl_seconds)
        return result
    finally:
        await redis.eval(_RELEASE_LOCK, 1, lock, token)


async def _with_lease(  # noqa: PLR0917 - one lease's parts
    redis: Any, lock: str, token: str, lease_seconds: int,
    body: Callable[[], Coroutine[Any, Any, Any]], task_name: str,
) -> Any:  # fmt: skip
    """Run ``body`` while renewing the lease every lease/4; stop it if the lease can't be proven.

    The key's TTL is reset to a full lease at each successful renewal, so it cannot expire
    earlier than ``last_renewal + lease``. The body is cancelled once ``lease/2`` has passed
    without a renewal (checked every lease/4, so at the latest at ``0.75 * lease``): before
    anyone else can take the lock. A renewal answering 0 (the token is no longer ours) stops it
    at once.
    """
    loop = asyncio.get_running_loop()
    work = asyncio.ensure_future(body())
    interval = lease_seconds / 4
    lease_ms = lease_seconds * 1000
    renewed_at = loop.time()
    try:
        while True:
            finished, _ = await asyncio.wait({work}, timeout=interval)
            if finished:
                return work.result()
            try:
                answer = await redis.eval(_RENEW_LOCK, 1, lock, token, lease_ms)
            except (RedisConnectionError, RedisTimeoutError, ConnectionError, TimeoutError):
                answer = None  # unknown: keep working only while the lease is surely ours
            if answer == 1:
                renewed_at = loop.time()
            if answer == 0 or loop.time() - renewed_at > lease_seconds / 2:
                log.warning("tenant_task_lease_lost", task=task_name, token_gone=answer == 0)
                raise LeaseLost("the task's lock lease could not be renewed")
    finally:
        if not work.done():
            work.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await work


LOCK_WAITS_HEADER: Final = "nexus_lock_waits"


def _lock_waits(request: Any, retries: int) -> int:
    """How many of this message's retries were lock waits (post-F1 header; 0 when absent).

    Clamped to ``[0, retries]``: a forged or garbled header can only move retries from one
    budget to the other, never add retries beyond what Celery has already counted."""
    value = getattr(request, LOCK_WAITS_HEADER, None)
    if value is None and isinstance(getattr(request, "headers", None), dict):
        value = request.headers.get(LOCK_WAITS_HEADER)
    try:
        waits = int(value) if value is not None else 0
    except (TypeError, ValueError):
        waits = 0
    return min(max(waits, 0), retries)


def _retry_headers(trace_id: str, waits: int) -> dict[str, Any]:
    """Headers of a retried message: the trace id (ADR-0043) and the lock-wait count."""
    return {CELERY_HEADER: trace_id, LOCK_WAITS_HEADER: waits}


def tenant_task_spec(name: str) -> TenantTaskSpec | None:
    """The registered policy of a tenant task (None for any other task)."""
    return _SPECS.get(name)


def tenant_task(
    *,
    name: str,
    purpose: SystemPurpose,
    enqueue_permission: str | None,
    allow_api_key: bool = False,
    max_retries: int = 3,
    retry_backoff_seconds: int = 2,
    idempotency_ttl_seconds: int = 86400,
    lock_ttl_seconds: int = 900,
    leased: bool = False,
) -> Callable[[Callable[..., Coroutine[Any, Any, Any]]], Any]:
    """Register ``async def body(ctx: TenantTaskContext, **payload)`` as a tenant task.

    ``purpose`` must be a reviewed *task* purpose. ``enqueue_permission`` is what a principal needs
    to enqueue it (``None``: no principal may enqueue it). Configuration errors fail at import.
    ``leased``: the idempotency lock is a renewed lease, so a crashed delivery's work is resumed
    by its redelivery (F1 fix; the body must be resumable).
    """
    if not name.startswith(TASK_NAME_PREFIX):
        raise ValueError(f"tenant task names must start with {TASK_NAME_PREFIX!r}")
    if purpose not in TASK_PURPOSES:
        raise ValueError(f"{purpose!r} is not a reviewed task purpose")
    if enqueue_permission is not None and enqueue_permission not in ALL_PERMISSIONS:
        raise ValueError(f"unknown permission: {enqueue_permission!r}")
    spec = TenantTaskSpec(
        name, purpose, enqueue_permission, allow_api_key, max_retries, retry_backoff_seconds,
        idempotency_ttl_seconds, lock_ttl_seconds, leased,
    )  # fmt: skip

    def decorator(fn: Callable[..., Coroutine[Any, Any, Any]]) -> Any:
        def run(self: Any, *args: Any, **kwargs: Any) -> Any:
            retries = int(self.request.retries or 0)
            # Post-F1: Celery counts lock waits and transient retries together; the waits travel
            # in a header so each kind has its own budget. The body sees transient attempts only.
            waits = _lock_waits(self.request, retries)
            attempt = retries - waits
            task_id = str(self.request.id or "")
            trace_id = valid_trace_id(getattr(self.request, CELERY_HEADER, None)) or new_trace_id()
            if args:  # payloads are keyword-only; positional data could hide a tenant id
                raise Reject("positional_arguments", requeue=False)
            try:
                return runner.run(
                    _execute(
                        spec,
                        fn,
                        task_id=task_id,
                        attempt=attempt,
                        kwargs=dict(kwargs),
                        trace_id=trace_id,
                    )
                )
            except TenantTaskRejected as exc:
                log.warning("tenant_task_rejected", task=spec.name, reason=exc.reason)
                raise Reject(exc.reason, requeue=False) from None
            except LockBusy as exc:
                # F1: waiting for another delivery's lease is not a failure of this one: its own
                # budget (max_waits), counted in the header, separate from max_retries.
                if waits < exc.max_waits:
                    raise self.retry(
                        exc=exc, countdown=exc.retry_in, max_retries=retries + 1,
                        headers=_retry_headers(trace_id, waits + 1),
                    ) from None  # fmt: skip
                log.error("tenant_task_failed", task=spec.name, error="LockBusy")
                raise
            except Exception as exc:
                if _is_transient(exc) and attempt < spec.max_retries:
                    log.warning(
                        "tenant_task_retry", task=spec.name, attempt=attempt,
                        error=type(exc).__name__,
                    )  # fmt: skip
                    # The bound is ours (attempt counts transient retries only); Celery's own
                    # ceiling just has to allow this one retry.
                    raise self.retry(
                        exc=exc,
                        countdown=spec.retry_backoff_seconds * (2**attempt),
                        max_retries=retries + 1,
                        headers=_retry_headers(trace_id, waits),
                    ) from None
                log.error("tenant_task_failed", task=spec.name, error=type(exc).__name__)
                raise

        run.__name__ = fn.__name__
        run.__doc__ = fn.__doc__
        if name in _SPECS:
            raise ValueError(f"tenant task {name!r} is already registered")
        _SPECS[name] = spec
        return shared_task(name=name, bind=True, acks_late=True)(run)

    return decorator


# ---------------------------------------------------------------------------- enqueue


def enqueue_tenant_task(
    task: Any,
    principal: Principal,
    *,
    idempotency_key: str | None = None,
    celery_app: Celery | None = None,
    **payload: Any,
) -> AsyncResult:
    """Publish a tenant task for the principal's own tenant (call it AFTER commit, plan §2.3).

    Raises ``TypeError`` for non-tenant tasks, ``ValueError`` for reserved payload keys or a bad
    idempotency key, ``PermissionError`` if the task can't be enqueued by principals, and
    ``AuthorizationDenied`` if the principal lacks the task's permission.

    ``celery_app`` (G2.2): publish through that app instead of the task's current app. The API
    process uses it with its own app built from its settings. Such a publish keeps no result
    subscription (``ignore_result``) and retries the broker briefly, then raises.
    """
    spec = _SPECS.get(getattr(task, "name", None) or "")
    if spec is None:
        raise TypeError("not a tenant task")
    if spec.enqueue_permission is None:
        raise PermissionError(f"{spec.name} cannot be enqueued by a principal")
    try:
        _check_payload(payload)
        key = _check_idempotency_key(idempotency_key)
    except TenantTaskRejected as exc:
        raise ValueError(exc.reason) from None
    authorize(principal, spec.enqueue_permission, allow_api_key=spec.allow_api_key)
    kwargs: dict[str, Any] = {"tenant_id": str(principal.tenant_id), **payload}
    if key is not None:
        kwargs["idempotency_key"] = key
    if celery_app is not None:
        sent: AsyncResult = celery_app.send_task(
            spec.name,
            kwargs=kwargs,
            headers=task_headers(),  # the request's trace id (ADR-0043)
            ignore_result=True,
            retry=True,
            retry_policy={"max_retries": 2, "interval_start": 0, "interval_step": 0.5,
                          "interval_max": 1},
        )  # fmt: skip
        return sent
    result: AsyncResult = task.apply_async(kwargs=kwargs, headers=task_headers())
    return result
