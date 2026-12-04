"""Runs one evaluation inside a tenant task (Phase 8, ADR-0047).

Each case is answered exactly as ``/v1/rag/query`` would answer it (the same retrieval options,
score floor, context budget, prompt profile, decline detection and validation), but through the
gateway's **system path** under ``task.evaluation``: local, standard-tier models only, usage
attributed to the task. The run is resumable: a case that already has a result is skipped, so a
redelivered message continues where the last one stopped. Cancellation is checked between cases.

Batches (Milestone 2): the worker runs an evaluation as a chain of bounded batches
(``nexus.tasks.evaluations``). A batch is the cases at positions ``start .. start + size - 1``
(positions are 1..n, fixed when the dataset is created), so its contents never depend on what
another delivery did: a redelivered or duplicated batch covers exactly the same cases. Progress is
the result rows themselves (``UNIQUE (run_id, case_id)``, inserted ``ON CONFLICT DO NOTHING``);
no separate checkpoint is needed. ``run()`` executes every batch in one call (tests, tools).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Final

from nexus.core.logging import get_logger
from nexus.core.tenancy import AsyncSession, TenantContext
from nexus.core.vectorstore import VectorStoreError
from nexus.modules.agents.runner import RunnerSettings, TaskScope
from nexus.modules.documents.embeddings import EmbeddingError
from nexus.modules.documents.retrieval import FOUND_BY_LEXICAL, ChunkRetriever
from nexus.modules.evaluations import repository as repo
from nexus.modules.evaluations.scoring import CaseScore, score_case, summarize
from nexus.modules.gateway.errors import GatewayError
from nexus.modules.gateway.service import ChatCommand, GatewayService
from nexus.modules.rag.prompt import build_messages, parse_answer, profile_for, select_sources

log = get_logger(__name__)
Transaction = Callable[[], AbstractAsyncContextManager[AsyncSession]]

# Milestone 2: a batch must stay far below RabbitMQ's 30-minute consumer timeout even when every
# case's model call runs to its deadline. Retrieval (query embedding, vector and lexical search)
# is budgeted separately per case.
BATCH_BUDGET_SECONDS: Final = 1200
RETRIEVAL_MARGIN_SECONDS: Final = 10


def batch_size(configured: int, model_deadline_seconds: float) -> int:
    """Cases per batch: the configured size, lowered so a batch of timeouts fits the budget."""
    fitting = int(BATCH_BUDGET_SECONDS // (model_deadline_seconds + RETRIEVAL_MARGIN_SECONDS))
    return max(1, min(configured, fitting))


@dataclass(frozen=True, slots=True)
class Answered:
    status: str
    text: str | None
    documents: list[uuid.UUID]


class EvaluationExecutor:
    def __init__(
        self,
        gateway: GatewayService,
        retriever: ChunkRetriever | None,
        settings: RunnerSettings,
        *,
        limit: int = 5,
        context_max_chars: int = 12_000,
        max_output_tokens: int = 512,
    ) -> None:
        self.gateway = gateway
        self.retriever = retriever
        self.settings = settings
        self.limit = limit
        self.context_max_chars = context_max_chars
        self.max_output_tokens = max_output_tokens

    async def run(
        self, transaction: Transaction, context: TenantContext, run_id: uuid.UUID, *,
        batch_cases: int = 25,
    ) -> dict[str, Any]:  # fmt: skip
        """Execute (or continue) the whole run in this call: every batch, one after the other."""
        started = await self.begin(transaction, run_id, batch_cases)
        if started.get("status") != "running":
            return started
        start, size = 1, int(started["batch_size"])
        while True:
            result = await self.run_batch(transaction, context, run_id, start, size)
            if result.get("status") != "continued":
                return result
            start = int(result["next_start"])

    async def begin(
        self, transaction: Transaction, run_id: uuid.UUID, batch_cases: int
    ) -> dict[str, Any]:
        """Start a queued run (or accept a running one): ``running`` with the batch size to use,
        or the run's end (``skipped``, ``failed``)."""
        async with transaction() as session:
            run = await repo.lock_run(session, run_id)
            if run is None or run.finished:
                return {"status": "skipped"}
            if run.status == "queued":
                await repo.set_status(session, run_id, "running")
        route = self.gateway.routes.get(run.model_alias)
        if self.retriever is None or route is None or route.external or route.quality:
            return await self._end(transaction, run_id, "failed", error="evaluation_unavailable")
        return {
            "status": "running",
            "batch_size": batch_size(batch_cases, self.gateway.deadline_for(route)),
        }

    async def run_batch(
        self, transaction: Transaction, context: TenantContext, run_id: uuid.UUID,
        start: int, size: int,
    ) -> dict[str, Any]:  # fmt: skip
        """Score the unscored cases at positions ``start .. start + size - 1``.

        Returns ``continued`` with ``next_start`` while cases remain after this batch; the last
        batch ends the run (``succeeded``). A run that is no longer running stops the batch:
        ``cancelled``, or ``skipped`` when it has ended otherwise."""
        async with transaction() as session:
            run = await repo.get_run(session, run_id)
            if run is None or run.status != "running":
                cancelled = run is not None and run.status == "cancelled"
                return {"status": "cancelled" if cancelled else "skipped"}
            cases = await repo.cases(session, run.dataset_id)
            done = await repo.scored_cases(session, run_id)
        route = self.gateway.routes.get(run.model_alias)
        if self.retriever is None or route is None or route.external or route.quality:
            return await self._end(transaction, run_id, "failed", error="evaluation_unavailable")
        end = start + size  # exclusive
        scored = 0
        for case in cases:
            if not start <= case.position < end or case.id in done:
                continue
            async with transaction() as session:
                current = await repo.get_run(session, run_id)
            if current is None or current.status != "running":
                return {"status": "cancelled"}
            await self._score(transaction, context, run_id, case, run.model_alias)
            scored += 1
        total = len(cases)
        if end <= total:
            return {"status": "continued", "next_start": end, "scored": scored}
        async with transaction() as session:
            rows = await repo.results(session, run_id)
        if len(rows) < total:
            # Not reachable through the chain (each batch publishes the next only after its own
            # cases are scored); a partial run is never reported as succeeded.
            return await self._end(transaction, run_id, "failed", error="evaluation_incomplete")
        summary = summarize([
            (CaseScore(r.passed, tuple(r.failures), r.retrieval_hit), r.answer_status, r.latency_ms)
            for r in rows
        ])  # fmt: skip
        return await self._end(transaction, run_id, "succeeded", summary=summary)

    async def next_start(self, transaction: Transaction, run_id: uuid.UUID, size: int) -> int:
        """Milestone 5 (recovery of a lost batch message): the first position of the batch that
        holds the run's first unscored case (or its last batch, when every case is scored: that
        batch then only ends the run). Batches are fixed position ranges of ``size``, so this is
        exactly the batch the lost message would have scored, under the same idempotency key."""
        async with transaction() as session:
            run = await repo.get_run(session, run_id)
            if run is None:
                return 1
            cases = await repo.cases(session, run.dataset_id)
            done = await repo.scored_cases(session, run_id)
        positions = [c.position for c in cases if c.id not in done] or [
            max((c.position for c in cases), default=1)
        ]
        return ((min(positions) - 1) // size) * size + 1

    async def fail(self, transaction: Transaction, run_id: uuid.UUID, code: str) -> dict[str, Any]:
        """Record a batch's final failure on the run (only while it has not ended)."""
        return await self._end(transaction, run_id, "failed", error=code)

    async def _score(
        self, transaction: Transaction, context: TenantContext, run_id: uuid.UUID,
        case: repo.CaseRow, alias: str,
    ) -> None:  # fmt: skip
        started = time.monotonic()
        try:
            answered = await self._answer(context, case.question, alias)
        except GatewayError as exc:
            answered = Answered(f"error_{exc.code}"[:40], None, [])
        except (EmbeddingError, VectorStoreError, ValueError):
            # One case's retrieval failure is that case's result, not the run's end.
            answered = Answered("error_retrieval", None, [])
        latency = round((time.monotonic() - started) * 1000)
        scored = score_case(
            case.expectation, answer_status=answered.status, answer=answered.text,
            retrieved_documents=answered.documents,
        )  # fmt: skip
        async with transaction() as session:
            await repo.insert_result(
                session, run_id, case.id, answer_status=answered.status, answer=answered.text,
                retrieved=answered.documents, retrieval_hit=scored.retrieval_hit,
                passed=scored.passed, failures=scored.failures, latency_ms=latency,
            )  # fmt: skip

    async def _answer(self, context: TenantContext, question: str, alias: str) -> Answered:
        assert self.retriever is not None  # noqa: S101 - checked by run()
        options: dict[str, bool] = {}
        if self.settings.second_hop:
            options["second_hop"] = True
        if self.settings.lexical:
            options["lexical"] = True
        chunks = await self.retriever.retrieve(
            TaskScope(context), question, limit=self.limit, **options
        )
        relevant = [
            c for c in chunks
            if c.found_by == FOUND_BY_LEXICAL or c.score >= self.settings.min_score
        ]  # fmt: skip
        sources = select_sources(relevant, max_chars=self.context_max_chars)
        documents = list(dict.fromkeys(s.chunk.document_id for s in sources))
        if not sources:
            return Answered("no_evidence", None, documents)
        route = self.gateway.routes.get(alias)
        temperature = self.settings.temperature if route is not None and route.temperature else None
        outcome = await self.gateway.system_chat(
            context,
            ChatCommand(
                model=alias,
                messages=build_messages(question, sources, profile=profile_for(route)),
                max_output_tokens=self.max_output_tokens,
                temperature=temperature,
            ),
            request_id=f"eval-{uuid.uuid4().hex}",
        )
        parsed = parse_answer(outcome.result.content, sources)
        status = "insufficient_evidence" if parsed.insufficient else "answered"
        return Answered(status, parsed.text, documents)

    async def _end(
        self, transaction: Transaction, run_id: uuid.UUID, status: str, *,
        summary: dict[str, Any] | None = None, error: str | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        async with transaction() as session:
            current = await repo.lock_run(session, run_id)
            if current is None or current.finished:
                return {"status": "skipped"}
            await repo.set_status(session, run_id, status, summary=summary, error_code=error)
        log.info("evaluation_finished", status=status, error_code=error,
                 cases=(summary or {}).get("cases"))  # fmt: skip
        return {"status": status, "error_code": error}
