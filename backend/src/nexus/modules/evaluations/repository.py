"""Evaluation storage (migration 0026). Tenant-confined by RLS; every query also filters on
``nexus_ctx_tenant()`` (ADR-0011)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from nexus.core.tenancy import AsyncSession
from nexus.modules.evaluations.scoring import Expectation

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})

_INSERT_DATASET = text(
    "INSERT INTO eval_datasets (id, tenant_id, name, description, case_count, created_by) "
    "VALUES (:id, nexus_ctx_tenant(), :name, :description, :count, :created_by) "
    "RETURNING id, name, description, case_count, created_by, created_at"
)
_INSERT_CASE = text(
    "INSERT INTO eval_cases (id, tenant_id, dataset_id, position, question, expected_documents, "
    "must_include, must_not_include, expect_decline) VALUES (:id, nexus_ctx_tenant(), :dataset, "
    ":position, :question, CAST(:docs AS uuid[]), CAST(:inc AS text[]), CAST(:exc AS text[]), "
    ":decline)"
)
_LIST_DATASETS = text(
    "SELECT id, name, description, case_count, created_by, created_at FROM eval_datasets "
    "WHERE tenant_id = nexus_ctx_tenant() ORDER BY created_at DESC LIMIT :limit"
)
_GET_DATASET = text(
    "SELECT id, name, description, case_count, created_by, created_at FROM eval_datasets "
    "WHERE tenant_id = nexus_ctx_tenant() AND id = :id"
)
_CASES = text(
    "SELECT id, position, question, expected_documents, must_include, must_not_include, "
    "expect_decline FROM eval_cases WHERE tenant_id = nexus_ctx_tenant() AND dataset_id = :id "
    "ORDER BY position"
)
_RUN_COLUMNS = (
    "id, dataset_id, model_alias, status, summary, error_code, created_by, created_at, "
    "started_at, finished_at"
)
_INSERT_RUN = text(
    "INSERT INTO eval_runs (id, tenant_id, dataset_id, model_alias, created_by) VALUES "
    "(:id, nexus_ctx_tenant(), :dataset, :model, :created_by) RETURNING id, dataset_id, "
    "model_alias, status, summary, error_code, created_by, created_at, started_at, finished_at"
)
_ACTIVE_RUNS = text(
    "SELECT count(*) FROM eval_runs WHERE tenant_id = nexus_ctx_tenant() "
    "AND status IN ('queued', 'running')"
)
_LOCK_STARTS = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('nexus.eval_runs:' || nexus_ctx_tenant(), 0))"
)
_GET_RUN = text(
    "SELECT id, dataset_id, model_alias, status, summary, error_code, created_by, created_at, "
    "started_at, finished_at FROM eval_runs WHERE tenant_id = nexus_ctx_tenant() AND id = :id"
)
_LOCK_RUN = text(
    "SELECT id, dataset_id, model_alias, status, summary, error_code, created_by, created_at, "
    "started_at, finished_at FROM eval_runs WHERE tenant_id = nexus_ctx_tenant() AND id = :id "
    "FOR UPDATE"
)
_LIST_RUNS = text(
    "SELECT id, dataset_id, model_alias, status, summary, error_code, created_by, created_at, "
    "started_at, finished_at FROM eval_runs WHERE tenant_id = nexus_ctx_tenant() "
    "AND (CAST(:dataset AS uuid) IS NULL OR dataset_id = CAST(:dataset AS uuid)) "
    "ORDER BY created_at DESC LIMIT :limit"
)
_SET_STATUS = text(
    "UPDATE eval_runs SET status = :status, summary = CAST(:summary AS jsonb), "
    "error_code = :error WHERE tenant_id = nexus_ctx_tenant() AND id = :id"
)
_INSERT_RESULT = text(
    "INSERT INTO eval_results (id, tenant_id, run_id, case_id, answer_status, answer, "
    "retrieved_documents, retrieval_hit, passed, failures, latency_ms) VALUES (:id, "
    "nexus_ctx_tenant(), :run, :case, :status, :answer, CAST(:docs AS uuid[]), :hit, :passed, "
    "CAST(:failures AS text[]), :latency) ON CONFLICT (run_id, case_id) DO NOTHING"
)
_SCORED_CASES = text(
    "SELECT case_id FROM eval_results WHERE tenant_id = nexus_ctx_tenant() AND run_id = :run"
)
_RESULTS = text(
    "SELECT r.case_id, c.position, c.question, r.answer_status, r.answer, "
    "r.retrieved_documents, r.retrieval_hit, r.passed, r.failures, r.latency_ms "
    "FROM eval_results r JOIN eval_cases c ON c.tenant_id = r.tenant_id AND c.id = r.case_id "
    "WHERE r.tenant_id = nexus_ctx_tenant() AND r.run_id = :run ORDER BY c.position"
)


@dataclass(frozen=True, slots=True)
class DatasetRow:
    id: uuid.UUID
    name: str
    description: str
    case_count: int
    created_by: uuid.UUID
    created_at: datetime


@dataclass(frozen=True, slots=True)
class CaseRow:
    id: uuid.UUID
    position: int
    question: str
    expectation: Expectation


@dataclass(frozen=True, slots=True)
class RunRow:
    id: uuid.UUID
    dataset_id: uuid.UUID
    model_alias: str
    status: str
    summary: dict[str, Any] | None
    error_code: str | None
    created_by: uuid.UUID
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL


@dataclass(frozen=True, slots=True)
class ResultRow:
    case_id: uuid.UUID
    position: int
    question: str
    answer_status: str
    answer: str | None
    retrieved_documents: list[uuid.UUID]
    retrieval_hit: bool | None
    passed: bool
    failures: list[str]
    latency_ms: int


class NameTaken(Exception):  # noqa: N818 - a refusal, not an error
    pass


def _dataset(r: Any) -> DatasetRow:
    return DatasetRow(r.id, r.name, r.description, r.case_count, r.created_by, r.created_at)


def _run(r: Any) -> RunRow:
    summary = json.loads(r.summary) if isinstance(r.summary, str) else r.summary
    return RunRow(
        r.id, r.dataset_id, r.model_alias, r.status, summary, r.error_code, r.created_by,
        r.created_at, r.started_at, r.finished_at,
    )  # fmt: skip


async def create_dataset(
    session: AsyncSession, *, name: str, description: str,
    cases: Sequence[tuple[str, Expectation]], created_by: uuid.UUID,
) -> DatasetRow:  # fmt: skip
    dataset_id = uuid.uuid4()
    try:
        async with session.begin_nested():
            row = (await session.execute(_INSERT_DATASET, {
                "id": dataset_id, "name": name, "description": description,
                "count": len(cases), "created_by": created_by,
            })).one()  # fmt: skip
    except IntegrityError as exc:
        if "uq_eval_datasets_tenant_name" in str(exc.orig):
            raise NameTaken() from None
        raise
    for position, (question, exp) in enumerate(cases, start=1):
        await session.execute(_INSERT_CASE, {
            "id": uuid.uuid4(), "dataset": dataset_id, "position": position, "question": question,
            "docs": [str(d) for d in exp.expected_documents], "inc": list(exp.must_include),
            "exc": list(exp.must_not_include), "decline": exp.expect_decline,
        })  # fmt: skip
    return _dataset(row)


async def list_datasets(session: AsyncSession, *, limit: int = 200) -> list[DatasetRow]:
    return [_dataset(r) for r in (await session.execute(_LIST_DATASETS, {"limit": limit})).all()]


async def get_dataset(session: AsyncSession, dataset_id: uuid.UUID) -> DatasetRow | None:
    row = (await session.execute(_GET_DATASET, {"id": dataset_id})).one_or_none()
    return _dataset(row) if row is not None else None


async def cases(session: AsyncSession, dataset_id: uuid.UUID) -> list[CaseRow]:
    rows = (await session.execute(_CASES, {"id": dataset_id})).all()
    return [
        CaseRow(
            r.id,
            r.position,
            r.question,
            Expectation(
                tuple(r.expected_documents),
                tuple(r.must_include),
                tuple(r.must_not_include),
                r.expect_decline,
            ),
        )
        for r in rows
    ]


async def lock_starts(session: AsyncSession) -> int:
    await session.execute(_LOCK_STARTS)
    return int((await session.execute(_ACTIVE_RUNS)).scalar_one())


async def insert_run(
    session: AsyncSession, dataset_id: uuid.UUID, model: str, created_by: uuid.UUID
) -> RunRow:
    params = {"id": uuid.uuid4(), "dataset": dataset_id, "model": model, "created_by": created_by}
    return _run((await session.execute(_INSERT_RUN, params)).one())


async def get_run(session: AsyncSession, run_id: uuid.UUID) -> RunRow | None:
    row = (await session.execute(_GET_RUN, {"id": run_id})).one_or_none()
    return _run(row) if row is not None else None


async def lock_run(session: AsyncSession, run_id: uuid.UUID) -> RunRow | None:
    row = (await session.execute(_LOCK_RUN, {"id": run_id})).one_or_none()
    return _run(row) if row is not None else None


async def list_runs(
    session: AsyncSession, *, dataset_id: uuid.UUID | None, limit: int = 100
) -> list[RunRow]:
    rows = await session.execute(_LIST_RUNS, {"dataset": dataset_id, "limit": limit})
    return [_run(r) for r in rows.all()]


async def set_status(
    session: AsyncSession, run_id: uuid.UUID, status: str, *,
    summary: dict[str, Any] | None = None, error_code: str | None = None,
) -> None:  # fmt: skip
    await session.execute(_SET_STATUS, {
        "id": run_id, "status": status, "error": error_code,
        "summary": json.dumps(summary) if summary is not None else None,
    })  # fmt: skip


async def insert_result(
    session: AsyncSession,
    run_id: uuid.UUID,
    case_id: uuid.UUID,
    *,
    answer_status: str,
    answer: str | None,
    retrieved: Sequence[uuid.UUID],
    retrieval_hit: bool | None,
    passed: bool,
    failures: Sequence[str],
    latency_ms: int,
) -> None:
    await session.execute(_INSERT_RESULT, {
        "id": uuid.uuid4(), "run": run_id, "case": case_id, "status": answer_status,
        "answer": answer[:4000] if answer else None, "docs": [str(d) for d in retrieved][:20],
        "hit": retrieval_hit, "passed": passed, "failures": list(failures)[:20],
        "latency": max(0, min(latency_ms, 3_600_000)),
    })  # fmt: skip


async def scored_cases(session: AsyncSession, run_id: uuid.UUID) -> set[uuid.UUID]:
    """The cases of a run that already have a result (Milestone 2: a batch skips them)."""
    return set((await session.execute(_SCORED_CASES, {"run": run_id})).scalars().all())


async def results(session: AsyncSession, run_id: uuid.UUID) -> list[ResultRow]:
    rows = (await session.execute(_RESULTS, {"run": run_id})).all()
    return [
        ResultRow(
            r.case_id,
            r.position,
            r.question,
            r.answer_status,
            r.answer,
            list(r.retrieved_documents),
            r.retrieval_hit,
            r.passed,
            list(r.failures),
            r.latency_ms,
        )
        for r in rows
    ]
