"""Document tenant tasks: ingestion and de-indexing (task G2.2, ADR-0025).

Both run on the ``ingest`` queue (routing in ``nexus.tasks.app``) under the reviewed purpose
``task.document_ingestion``, inside the tenant framework (ADR-0018): a fresh tenant-scoped database
context per transaction, no user, rejections dead-lettered and audited. The worker holds the Qdrant
admin key; the API only publishes.

Retries: a retryable :class:`IngestionError` (storage or vector store unavailable) and transient
database or connection errors are retried by the framework with backoff. When the last attempt
fails, the failure is recorded on the ingestion (``failed`` with its error code) instead of leaving
it ``processing``. There is no idempotency key on purpose: every step is idempotent, and a key's
lock would block a redelivery after a worker crash for the lock's lifetime.

Embeddings (G2.3, ADR-0026): the ``ingest`` queue is consumed only by the dedicated ingest-worker
(one process, one task at a time), the only worker configured with ``NEXUS_EMBEDDING_PROVIDER``.
Its embedder is built once per process and loads the model on the first ingestion, then reuses it.
A worker without embedding settings never loads a model: an ingestion it receives fails with
``embedding_not_configured`` and stays pending. De-indexing never needs the model.

Ranges (G3.5 C, ADR-0038; reworked in the G3.5 follow-up): a large document's ingestion task
only prepares it (read, chunk, store the chunks) and returns ``continued``. Its screening
(``screen_large``) and then every range (``index_range``, one task per range) run on the
``ingest_bulk`` queue (consumed by the same ingest-worker). Between two ranges the worker takes the
next message of either queue, so a small upload waits at most one range instead of a whole large
document. ``index_range`` can't be enqueued by any principal: only this module publishes it, for
the tenant of the task that is running, with an idempotency key (document, checkpoint, attempt) so
a duplicated continuation runs once. A range's final failure is recorded on the ingestion exactly
like an ingestion failure; retrying the document resumes at the last checkpoint.

Re-screening (G3.5 A3, ADR-0039): ``rescreen`` walks the tenant's ready documents in pages of
``rescreen.PAGE_SIZE`` and applies the trust policy to each (``modules.documents.rescreen``). It
needs no embedding model, so it runs on the ``default`` queue. Each page is one task: the next page
is published with its keyset cursor, so a run survives worker restarts, and documents already
screened by the current rules are skipped, so an interrupted or repeated run only does what is
left. One document's failure is counted and logged; it neither stops the run nor rolls back other
documents. Owners and admins enqueue it (``tenant:update``, user sessions only).

Shadow judge (G3.5 follow-up, ADR-0040): with ``NEXUS_JUDGE_MODEL_ALIAS`` set, a document that
becomes ready also gets a ``judge`` task on the ``default`` queue, under its own reviewed purpose
``task.security_screening``. The task asks a local model, through the gateway's system path,
whether candidate sentences look like instructions to an AI reader, and appends one counts-only
verdict row. It is strictly a shadow: nothing reads the verdict to decide anything, the task
cannot change a document or its trust level, and every failure (publish, model, timeout,
database) is logged and swallowed, so ingestion and answers never depend on it. No principal can
enqueue it; only this module publishes it, for the running task's own tenant.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections import Counter
from typing import Any, Final

from celery import Celery, current_app

from nexus.core.async_runner import runner
from nexus.core.config import Settings
from nexus.core.logging import get_logger
from nexus.core.security.principal import Principal
from nexus.core.tenancy import SystemPurpose
from nexus.core.tracing import task_headers
from nexus.modules.audit.service import AuditService
from nexus.modules.documents import repository as repo
from nexus.modules.documents.embeddings import Embedder, build_embedder
from nexus.modules.documents.ingestion import DocumentIngestor, IngestionError, canonical_text
from nexus.modules.documents.judge import JUDGE_VERSION, judge_document
from nexus.modules.documents.rescreen import PAGE_SIZE, rescreen_document
from nexus.modules.documents.screening import SCREENING_VERSION
from nexus.modules.gateway.providers.base import ChatMessage
from nexus.modules.gateway.service import ChatCommand, GatewayService, build_gateway_service
from nexus.tasks.base import worker_container
from nexus.tasks.tenancy import (
    TenantTaskContext,
    TenantTaskRejected,
    TransientTaskError,
    _is_transient,
    enqueue_tenant_task,
    tenant_task,
)

log = get_logger(__name__)

MAX_RETRIES: Final = 3
INGEST_TASK: Final = "nexus.tenant.documents.ingest"
DEINDEX_TASK: Final = "nexus.tenant.documents.deindex"
REINDEX_TASK: Final = "nexus.tenant.documents.reindex"
INDEX_RANGE_TASK: Final = "nexus.tenant.documents.index_range"
SCREEN_LARGE_TASK: Final = "nexus.tenant.documents.screen_large"
RESCREEN_TASK: Final = "nexus.tenant.documents.rescreen"
JUDGE_TASK: Final = "nexus.tenant.documents.judge"
# A verdict line is a number and one word per sentence; eight sentences fit easily.
JUDGE_MAX_OUTPUT_TOKENS: Final = 128
MAX_START: Final = 1_000_000


def _document_id(value: object) -> uuid.UUID:
    """Canonical lowercase UUID string only; anything else is a rejected (dead-lettered) message."""
    if not isinstance(value, str):
        raise TenantTaskRejected("invalid_document_id")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise TenantTaskRejected("invalid_document_id") from None
    if str(parsed) != value:
        raise TenantTaskRejected("invalid_document_id")
    return parsed


# One embedder per process and configuration: the model is loaded once and reused by every task.
_embedders: dict[tuple[object, ...], Embedder | None] = {}
_embedders_lock = threading.Lock()


def process_embedder(settings: Settings) -> Embedder | None:
    """This process's embedder for ``settings``, built once (constructing it loads nothing)."""
    key = (
        settings.embedding_provider,
        settings.embedding_cache_dir,
        settings.embedding_threads,
        settings.env,
    )
    with _embedders_lock:
        if key not in _embedders:
            _embedders[key] = build_embedder(settings)
        return _embedders[key]


def _start(value: object) -> int:
    """A checkpoint position: a plain non-negative integer, anything else is rejected."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_START:
        raise TenantTaskRejected("invalid_range_start")
    return value


async def _ingestor() -> DocumentIngestor:
    container = await worker_container()
    return DocumentIngestor(
        container.storage,
        container.vectors,
        process_embedder(container.settings),
        chunk_size=container.settings.ingest_chunk_size,
        chunk_overlap=container.settings.ingest_chunk_overlap,
        range_chunks=container.settings.ingest_range_chunks,
    )


async def _continue(ctx: TenantTaskContext, document_id: uuid.UUID, result: dict[str, Any]) -> None:
    """Publish the next range of a large document for the running task's own tenant.

    Through the app executing this task (captured here: Celery's current app is thread-local).
    The broker is retried briefly; if it stays unavailable, ``TransientTaskError`` retries this
    task, whose next run finds the checkpoint at this range's end and publishes again.
    """
    attempts = int(result.get("attempts") or 0)
    app = current_app._get_current_object()
    kwargs: dict[str, Any] = {"tenant_id": str(ctx.tenant_id), "document_id": str(document_id)}
    if result.get("step") == "screen":
        # A prepared large document: its screening runs first, as its own bulk task.
        task = SCREEN_LARGE_TASK
        kwargs["idempotency_key"] = f"{document_id}:screen:{attempts}"
    else:
        task = INDEX_RANGE_TASK
        start = _start(result.get("next_start"))
        kwargs.update(start=start, idempotency_key=f"{document_id}:{start}:{attempts}")
    try:
        await asyncio.to_thread(
            app.send_task,
            task,
            kwargs=kwargs,
            headers=task_headers(),
            ignore_result=True,
            retry=True,
            retry_policy={"max_retries": 3, "interval_start": 0, "interval_step": 1,
                          "interval_max": 2},
        )  # fmt: skip
    except Exception as exc:
        log.warning("document_range_publish_failed", exc_type=type(exc).__name__)
        raise TransientTaskError("range_publish_failed") from None


async def _record_failure(
    ingestor: DocumentIngestor, document_id: uuid.UUID, code: str, ctx: TenantTaskContext
) -> None:
    try:
        await ingestor.mark_failed(document_id, code, ctx.transaction)
    except Exception as exc:  # the original failure stays the one reported
        log.error("document_ingest_failure_not_recorded", exc_type=type(exc).__name__)


@tenant_task(
    name=INGEST_TASK,
    purpose=SystemPurpose.TASK_DOCUMENT_INGESTION,
    enqueue_permission="documents:write",
    allow_api_key=True,
    max_retries=MAX_RETRIES,
)
async def ingest_document(
    ctx: TenantTaskContext, document_id: str, expect_attempts: int | None = None
) -> dict[str, Any]:
    """Chunk, embed and index one document of the task's tenant.

    ``expect_attempts``: set only by the task reconciler (Milestone 5); see ``ingest``."""
    doc_id = _document_id(document_id)
    if expect_attempts is not None and (
        isinstance(expect_attempts, bool)
        or not isinstance(expect_attempts, int)
        or not 0 <= expect_attempts <= 100_000
    ):
        raise TenantTaskRejected("invalid_expect_attempts")
    ingestor = await _ingestor()
    retries_left = ctx.attempt < MAX_RETRIES
    try:
        result = await ingestor.ingest(
            ctx.tenant_id, doc_id, ctx.transaction, expect_attempts=expect_attempts
        )
    except TenantTaskRejected:
        raise
    except IngestionError as exc:
        if exc.retryable and retries_left:
            raise TransientTaskError(exc.code) from None
        await _record_failure(ingestor, doc_id, exc.code, ctx)
        log.warning("document_ingest_failed", error_code=exc.code, attempt=ctx.attempt)
        return {"status": "failed", "error_code": exc.code}
    except Exception as exc:
        if _is_transient(exc) and retries_left:
            raise
        await _record_failure(ingestor, doc_id, "internal_error", ctx)
        raise
    if result.get("status") == "continued":
        await _continue(ctx, doc_id, result)
        log.info(
            "document_ingest_continued",
            indexed=result.get("indexed"),
            total=result.get("total"),
        )
        return result
    log.info(
        "document_ingest_finished",
        status=result.get("status"),
        chunks=result.get("chunks"),
        trust_level=result.get("trust_level"),
    )
    await _publish_judge(ctx, doc_id, result)
    return result


@tenant_task(
    name=INDEX_RANGE_TASK,
    purpose=SystemPurpose.TASK_DOCUMENT_INGESTION,
    enqueue_permission=None,  # published only by the ingestion chain, never by a principal
    max_retries=MAX_RETRIES,
    # Post-F1: a crashed worker's range is resumed by its redelivery once the lease lapses
    # (checkpointed and idempotent: it only acts when the checkpoint equals its start).
    leased=True,
)
async def index_document_range(
    ctx: TenantTaskContext, document_id: str, start: int
) -> dict[str, Any]:
    """Index one chunk range of a large document of the task's tenant (G3.5 C, ADR-0038)."""
    doc_id = _document_id(document_id)
    first = _start(start)
    ingestor = await _ingestor()
    retries_left = ctx.attempt < MAX_RETRIES
    try:
        result = await ingestor.index_range(ctx.tenant_id, doc_id, first, ctx.transaction)
    except TenantTaskRejected:
        raise
    except IngestionError as exc:
        if exc.retryable and retries_left:
            raise TransientTaskError(exc.code) from None
        await _record_failure(ingestor, doc_id, exc.code, ctx)
        log.warning("document_range_failed", error_code=exc.code, attempt=ctx.attempt, start=first)
        return {"status": "failed", "error_code": exc.code}
    except Exception as exc:
        if _is_transient(exc) and retries_left:
            raise
        await _record_failure(ingestor, doc_id, "internal_error", ctx)
        raise
    if result.get("status") == "continued":
        await _continue(ctx, doc_id, result)
    else:
        await _publish_judge(ctx, doc_id, result)
    # Counts and states only: never chunk text.
    log.info(
        "document_range_finished",
        status=result.get("status"),
        reason=result.get("reason"),
        start=first,
        indexed=result.get("indexed"),
        total=result.get("total"),
        chunks=result.get("chunks"),
        trust_level=result.get("trust_level"),
    )
    return result


@tenant_task(
    name=SCREEN_LARGE_TASK,
    purpose=SystemPurpose.TASK_DOCUMENT_INGESTION,
    enqueue_permission=None,  # published only by the ingestion chain, never by a principal
    max_retries=MAX_RETRIES,
    leased=True,  # post-F1: same as the range task (screening is skipped once checkpointed)
)
async def screen_large_document(ctx: TenantTaskContext, document_id: str) -> dict[str, Any]:
    """Screen a prepared large document, then start its ranges (G3.5 follow-up, ADR-0038)."""
    doc_id = _document_id(document_id)
    ingestor = await _ingestor()
    retries_left = ctx.attempt < MAX_RETRIES
    try:
        result = await ingestor.screen_large(ctx.tenant_id, doc_id, ctx.transaction)
    except TenantTaskRejected:
        raise
    except IngestionError as exc:
        if exc.retryable and retries_left:
            raise TransientTaskError(exc.code) from None
        await _record_failure(ingestor, doc_id, exc.code, ctx)
        log.warning("document_screen_failed", error_code=exc.code, attempt=ctx.attempt)
        return {"status": "failed", "error_code": exc.code}
    except Exception as exc:
        if _is_transient(exc) and retries_left:
            raise
        await _record_failure(ingestor, doc_id, "internal_error", ctx)
        raise
    if result.get("status") == "continued":
        await _continue(ctx, doc_id, result)
    # Counts and states only: never chunk text.
    log.info(
        "document_screen_finished",
        status=result.get("status"),
        reason=result.get("reason"),
        total=result.get("total"),
    )
    return result


@tenant_task(
    name=DEINDEX_TASK,
    purpose=SystemPurpose.TASK_DOCUMENT_INGESTION,
    enqueue_permission="documents:write",
    allow_api_key=True,
    max_retries=MAX_RETRIES,
)
async def deindex_document(ctx: TenantTaskContext, document_id: str) -> dict[str, Any]:
    """Remove a deleted document's vectors. A live document is left untouched."""
    doc_id = _document_id(document_id)
    ingestor = await _ingestor()
    try:
        return await ingestor.deindex(ctx.tenant_id, doc_id, ctx.transaction)
    except IngestionError as exc:
        if exc.retryable and ctx.attempt < MAX_RETRIES:
            raise TransientTaskError(exc.code) from None
        # Retrieval already ignores the deleted document; the points are only dead weight.
        log.error("document_deindex_failed", error_code=exc.code)
        return {"status": "failed", "error_code": exc.code}


@tenant_task(
    name=REINDEX_TASK,
    purpose=SystemPurpose.TASK_DOCUMENT_INGESTION,
    enqueue_permission="documents:write",
    allow_api_key=True,
    max_retries=MAX_RETRIES,
)
async def reindex_document(ctx: TenantTaskContext, document_id: str) -> dict[str, Any]:
    """Rebuild a ready document's vectors from its stored chunks (G2.9, ADR-0032).

    Same queue, purpose and retry policy as ingestion. Retryable failures (vector store outage, a
    partial upload) are retried with backoff; a final failure is logged and returned, but the
    ingestion record is never changed: the document stays ``ready`` and can be re-indexed again.
    Every step is idempotent, so redelivery or a duplicate request is harmless.
    """
    doc_id = _document_id(document_id)
    ingestor = await _ingestor()
    retries_left = ctx.attempt < MAX_RETRIES
    try:
        result = await ingestor.reindex(ctx.tenant_id, doc_id, ctx.transaction)
    except TenantTaskRejected:
        raise
    except IngestionError as exc:
        if exc.retryable and retries_left:
            raise TransientTaskError(exc.code) from None
        log.warning("document_reindex_failed", error_code=exc.code, attempt=ctx.attempt)
        return {"status": "failed", "error_code": exc.code}
    except Exception as exc:
        if _is_transient(exc) and retries_left:
            raise
        log.error("document_reindex_error", exc_type=type(exc).__name__, attempt=ctx.attempt)
        raise
    # Counts and states only: never chunk text.
    log.info(
        "document_reindex_finished",
        status=result.get("status"),
        reason=result.get("reason"),
        chunks=result.get("chunks"),
        points_before=result.get("points_before"),
        points_after=result.get("points_after"),
        trust_level=result.get("trust_level"),
        screened=result.get("screened"),
    )
    return result


# ---------------------------------------------------------------------------- shadow judge


async def _publish_judge(
    ctx: TenantTaskContext, document_id: uuid.UUID, result: dict[str, Any]
) -> None:
    """Queue the shadow judge for a document that just became ready. Never raises.

    Only when a judge model is configured for this process. A failed publish is logged and
    forgotten: ingestion has already succeeded and must stay that way.
    """
    if result.get("status") != "ready":
        return
    try:
        container = await worker_container()
        if container.settings.judge_model_alias is None:
            return
        app = current_app._get_current_object()
        await asyncio.to_thread(
            app.send_task,
            JUDGE_TASK,
            headers=task_headers(),
            kwargs={
                "tenant_id": str(ctx.tenant_id),
                "document_id": str(document_id),
                "idempotency_key": f"judge:{document_id}:{JUDGE_VERSION}:{SCREENING_VERSION}",
            },
            ignore_result=True,
        )
    except Exception as exc:
        log.warning("document_judge_publish_failed", exc_type=type(exc).__name__)


# One gateway per worker container (event loop): its HTTP client and concurrency limit are shared
# by every judge task of the process.
_gateways: dict[int, GatewayService] = {}
_gateways_lock = threading.Lock()


def process_gateway(container: Any) -> GatewayService:
    """This worker's gateway, built once from the operator's routes file."""
    with _gateways_lock:
        gateway = _gateways.get(id(container))
        if gateway is None:
            gateway = build_gateway_service(container.settings, container.db, container.redis)
            _gateways[id(container)] = gateway
            runner.add_shutdown_callback(gateway.aclose)
        return gateway


class GatewayJudge:
    """The judge's model: one chat completion per batch through the gateway's system path.

    The gateway enforces everything that matters (task context with the screening purpose, local
    standard-tier route, deadline, concurrency, usage record). Nothing is logged here: the
    sentences and the reply never leave this call.
    """

    def __init__(self, gateway: GatewayService, ctx: TenantTaskContext, alias: str) -> None:
        self._gateway = gateway
        self._context = ctx.database_context
        self.model_alias = alias
        route = gateway.routes.get(alias)
        self._temperature = 0.0 if route is not None and route.temperature else None

    async def complete(self, system: str, user: str) -> str:
        outcome = await self._gateway.system_chat(
            self._context,
            ChatCommand(
                model=self.model_alias,
                messages=(ChatMessage("system", system), ChatMessage("user", user)),
                max_output_tokens=JUDGE_MAX_OUTPUT_TOKENS,
                temperature=self._temperature,
            ),
            request_id=f"judge-{uuid.uuid4().hex}",
        )
        return outcome.result.content


async def _judge(
    ctx: TenantTaskContext, document_id: uuid.UUID, container: Any, alias: str
) -> dict[str, Any]:
    async with ctx.transaction() as session:
        state = await repo.judge_state(
            session,
            document_id,
            judge_version=JUDGE_VERSION,
            screening_version=SCREENING_VERSION,
        )
        if state is None or not state.ready:
            return {"status": "skipped", "reason": "not_ready"}
        if state.judged:
            return {"status": "skipped", "reason": "already_judged"}
        rows = await repo.stored_chunks(session, document_id)
    gateway = process_gateway(container)
    route = gateway.routes.get(alias)
    if route is None or route.external or route.quality:
        # A configuration mistake: say so once per task instead of one error per batch.
        log.error("document_judge_route_refused", model_alias=alias, found=route is not None)
        return {"status": "failed", "reason": "judge_route_refused"}
    model = GatewayJudge(gateway, ctx, alias)
    try:
        async with asyncio.timeout(container.settings.judge_timeout_seconds):
            verdict = await judge_document(canonical_text(rows), model)
    except TimeoutError:
        log.warning("document_judge_timed_out", model_alias=alias)
        return {"status": "failed", "reason": "timeout"}
    async with ctx.transaction() as session:
        await repo.insert_judge_verdict(
            session,
            document_id,
            judge_version=verdict.judge_version,
            screening_version=verdict.screening_version,
            model_alias=verdict.model_alias,
            candidates=verdict.candidates,
            judged=verdict.judged,
            injection_votes=verdict.injection_votes,
            errors=verdict.errors,
            latency_ms=verdict.latency_ms,
        )
    # Counts only: never a sentence, a reply or a document name.
    log.info(
        "document_judged",
        model_alias=alias,
        candidates=verdict.candidates,
        judged=verdict.judged,
        injection_votes=verdict.injection_votes,
        errors=verdict.errors,
        latency_ms=verdict.latency_ms,
    )
    return {
        "status": "judged",
        "candidates": verdict.candidates,
        "judged": verdict.judged,
        "injection_votes": verdict.injection_votes,
        "errors": verdict.errors,
    }


@tenant_task(
    name=JUDGE_TASK,
    purpose=SystemPurpose.TASK_SECURITY_SCREENING,
    enqueue_permission=None,  # published only after an ingestion, never by a principal
    max_retries=0,
)
async def judge_document_shadow(ctx: TenantTaskContext, document_id: str) -> dict[str, Any]:
    """Record a shadow judge verdict for one ready document of the task's tenant (ADR-0040).

    Best effort by design: any failure is logged (its type only) and returned as ``failed``. The
    task is never retried, never changes a document and never raises into the worker except for
    a rejected message.
    """
    doc_id = _document_id(document_id)
    try:
        container = await worker_container()
        alias = container.settings.judge_model_alias
        if alias is None:
            return {"status": "skipped", "reason": "judge_disabled"}
        return await _judge(ctx, doc_id, container, alias)
    except TenantTaskRejected:
        raise
    except Exception as exc:
        log.error("document_judge_failed", exc_type=type(exc).__name__)
        return {"status": "failed", "reason": "error"}


def _cursor(value: object) -> uuid.UUID | None:
    """The keyset cursor of a re-screen page: absent, or a canonical document id."""
    if value is None:
        return None
    return _document_id(value)


@tenant_task(
    name=RESCREEN_TASK,
    purpose=SystemPurpose.TASK_DOCUMENT_INGESTION,
    enqueue_permission="tenant:update",  # owners and admins, user sessions only
    allow_api_key=False,
    max_retries=MAX_RETRIES,
)
async def rescreen_documents(
    ctx: TenantTaskContext, after: str | None = None, version: str | None = None
) -> dict[str, Any]:
    """Re-screen one page of the tenant's ready documents, then publish the next page."""
    cursor = _cursor(after)
    if version is not None and version != SCREENING_VERSION:
        # A run started before a deployment changed the rules: stop; a new request starts over.
        log.warning("document_rescreen_version_changed")
        return {"status": "stopped", "reason": "screening_version_changed"}
    container = await worker_container()
    audit = AuditService(container.db)
    async with ctx.transaction() as session:
        page = await repo.rescreen_candidates(session, after=cursor, limit=PAGE_SIZE)
    outcomes: Counter[str] = Counter()
    for document_id in page:
        try:
            outcomes[
                await rescreen_document(document_id, ctx.transaction, audit, ctx.tenant_id)
            ] += 1
        except TenantTaskRejected:
            raise
        except Exception as exc:
            if _is_transient(exc) and ctx.attempt < MAX_RETRIES:
                raise  # the page is retried; finished documents are skipped by version
            outcomes["failed"] += 1
            log.error("document_rescreen_failed", exc_type=type(exc).__name__)
    if len(page) == PAGE_SIZE:
        await _publish_next(ctx, RESCREEN_TASK, after=str(page[-1]), version=SCREENING_VERSION)
    # Counts only: never document text.
    log.info(
        "document_rescreen_page",
        documents=len(page),
        more=len(page) == PAGE_SIZE,
        screening_version=SCREENING_VERSION,
        **dict(outcomes),
    )
    return {"status": "done" if len(page) < PAGE_SIZE else "continued", **dict(outcomes)}


async def _publish_next(ctx: TenantTaskContext, task: str, **payload: Any) -> None:
    """Publish the next step of a chained task for the running task's own tenant."""
    app = current_app._get_current_object()
    try:
        await asyncio.to_thread(
            app.send_task,
            task,
            kwargs={"tenant_id": str(ctx.tenant_id), **payload},
            ignore_result=True,
            retry=True,
            retry_policy={"max_retries": 3, "interval_start": 0, "interval_step": 1,
                          "interval_max": 2},
        )  # fmt: skip
    except Exception as exc:
        log.warning("document_task_continue_failed", task=task, exc_type=type(exc).__name__)
        raise TransientTaskError("continue_publish_failed") from None


class CeleryDocumentDispatcher:
    """Publishes the document tasks from the API through the API's own Celery app."""

    def __init__(self, celery_app: Celery) -> None:
        self._app = celery_app

    async def ingest(self, principal: Principal, document_id: uuid.UUID) -> None:
        await self._publish(ingest_document, principal, document_id)

    async def deindex(self, principal: Principal, document_id: uuid.UUID) -> None:
        await self._publish(deindex_document, principal, document_id)

    async def reindex(self, principal: Principal, document_id: uuid.UUID) -> None:
        await self._publish(reindex_document, principal, document_id)

    async def rescreen(self, principal: Principal) -> None:
        await asyncio.to_thread(
            enqueue_tenant_task,
            rescreen_documents,
            principal,
            celery_app=self._app,
            version=SCREENING_VERSION,
        )

    async def _publish(self, task: Any, principal: Principal, document_id: uuid.UUID) -> None:
        # Publishing is blocking (kombu): keep it off the event loop.
        await asyncio.to_thread(
            enqueue_tenant_task, task, principal, celery_app=self._app, document_id=str(document_id)
        )
