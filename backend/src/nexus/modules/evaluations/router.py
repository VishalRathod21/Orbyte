"""``/v1/evals`` (Phase 8, ADR-0047). User sessions only.

* ``POST /v1/evals/datasets`` (``evals:write``): a named set of 1-500 cases, each a question with
  deterministic expectations (``expected_documents``, ``must_include``, ``must_not_include``,
  ``expect_decline``). Datasets are immutable: a changed set is a new dataset.
* ``GET /v1/evals/datasets``, ``GET /v1/evals/datasets/{id}`` (``evals:read``).
* ``POST /v1/evals/datasets/{id}/runs`` (``evals:write``, ``{model?}``): 202 with the queued run.
* ``GET /v1/evals/runs``, ``GET /v1/evals/runs/{id}`` (``evals:read``): the run, its summary and
  one result per case (answer status, answer, retrieved documents, pass or fail and why).
* ``POST /v1/evals/runs/{id}/cancel`` (``evals:write``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nexus.core.security.principal import Principal
from nexus.modules.evaluations.errors import EvaluationError
from nexus.modules.evaluations.repository import CaseRow, DatasetRow, ResultRow, RunRow
from nexus.modules.evaluations.scoring import Expectation
from nexus.modules.evaluations.service import EvaluationService
from nexus.modules.identity.deps import MetaDep, require

router = APIRouter(prefix="/v1/evals", tags=["evaluations"])
NO_STORE = {"Cache-Control": "no-store"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _phrases(values: list[str]) -> list[str]:
    cleaned = [" ".join(v.split()) for v in values]
    if any(not v or len(v) > 200 or any(ord(c) < 32 for c in v) for v in cleaned):
        raise ValueError("phrases are 1-200 printable characters")
    return cleaned


class CaseIn(_Strict):
    question: str = Field(min_length=1, max_length=2000)
    expected_documents: list[uuid.UUID] = Field(default_factory=list, max_length=10)
    must_include: list[str] = Field(default_factory=list, max_length=10)
    must_not_include: list[str] = Field(default_factory=list, max_length=10)
    expect_decline: bool = False

    _inc = field_validator("must_include")(lambda cls, v: _phrases(v))
    _exc = field_validator("must_not_include")(lambda cls, v: _phrases(v))

    @field_validator("question")
    @classmethod
    def _question(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("the question is empty or invalid")
        return value


class DatasetIn(_Strict):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    cases: list[CaseIn] = Field(min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ord(c) < 32 for c in cleaned):
            raise ValueError("the name must be one printable line")
        return cleaned


class RunIn(_Strict):
    model: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,63}$")


class DatasetOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    case_count: int
    created_by: uuid.UUID
    created_at: datetime


class CaseOut(BaseModel):
    id: uuid.UUID
    position: int
    question: str
    expected_documents: list[uuid.UUID]
    must_include: list[str]
    must_not_include: list[str]
    expect_decline: bool


class DatasetDetailOut(DatasetOut):
    cases: list[CaseOut]


class DatasetListOut(BaseModel):
    items: list[DatasetOut]


class RunOut(BaseModel):
    id: uuid.UUID
    dataset_id: uuid.UUID
    model: str
    status: str
    summary: dict[str, Any] | None
    error_code: str | None
    created_by: uuid.UUID
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ResultOut(BaseModel):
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


class RunDetailOut(RunOut):
    results: list[ResultOut]


class RunListOut(BaseModel):
    items: list[RunOut]


def _dataset(row: DatasetRow) -> DatasetOut:
    return DatasetOut(id=row.id, name=row.name, description=row.description,
                      case_count=row.case_count, created_by=row.created_by,
                      created_at=row.created_at)  # fmt: skip


def _case(row: CaseRow) -> CaseOut:
    e = row.expectation
    return CaseOut(id=row.id, position=row.position, question=row.question,
                   expected_documents=list(e.expected_documents),
                   must_include=list(e.must_include), must_not_include=list(e.must_not_include),
                   expect_decline=e.expect_decline)  # fmt: skip


def _run(row: RunRow) -> RunOut:
    return RunOut(id=row.id, dataset_id=row.dataset_id, model=row.model_alias, status=row.status,
                  summary=row.summary, error_code=row.error_code, created_by=row.created_by,
                  created_at=row.created_at, started_at=row.started_at,
                  finished_at=row.finished_at)  # fmt: skip


def _result(row: ResultRow) -> ResultOut:
    return ResultOut(case_id=row.case_id, position=row.position, question=row.question,
                     answer_status=row.answer_status, answer=row.answer,
                     retrieved_documents=row.retrieved_documents,
                     retrieval_hit=row.retrieval_hit, passed=row.passed, failures=row.failures,
                     latency_ms=row.latency_ms)  # fmt: skip


def get_evals(request: Request) -> EvaluationService:
    service: EvaluationService = request.app.state.evaluations
    return service


EvalsDep = Annotated[EvaluationService, Depends(get_evals)]
Reader = Annotated[Principal, Depends(require("evals:read"))]
Writer = Annotated[Principal, Depends(require("evals:write"))]


@router.post("/datasets", response_model=DatasetOut, status_code=status.HTTP_201_CREATED)
async def create_dataset(body: DatasetIn, principal: Writer, evals: EvalsDep,
                         meta: MetaDep) -> DatasetOut:  # fmt: skip
    cases = [
        (c.question, Expectation(tuple(c.expected_documents), tuple(c.must_include),
                                 tuple(c.must_not_include), c.expect_decline))
        for c in body.cases
    ]  # fmt: skip
    row = await evals.create_dataset(principal, name=body.name, description=body.description,
                                     cases=cases, meta=meta)  # fmt: skip
    return _dataset(row)


@router.get("/datasets", response_model=DatasetListOut)
async def list_datasets(principal: Reader, evals: EvalsDep) -> DatasetListOut:
    return DatasetListOut(items=[_dataset(r) for r in await evals.list_datasets(principal)])


@router.get("/datasets/{dataset_id}", response_model=DatasetDetailOut)
async def get_dataset(
    dataset_id: uuid.UUID, principal: Reader, evals: EvalsDep
) -> DatasetDetailOut:
    row, cases = await evals.get_dataset(principal, dataset_id)
    return DatasetDetailOut(**_dataset(row).model_dump(), cases=[_case(c) for c in cases])


@router.post("/datasets/{dataset_id}/runs", response_model=RunOut,
             status_code=status.HTTP_202_ACCEPTED)  # fmt: skip
async def start_run(dataset_id: uuid.UUID, body: RunIn, principal: Writer, evals: EvalsDep,
                    meta: MetaDep) -> RunOut:  # fmt: skip
    return _run(await evals.start_run(principal, dataset_id, model=body.model, meta=meta))


@router.get("/runs", response_model=RunListOut)
async def list_runs(principal: Reader, evals: EvalsDep,
                    dataset_id: uuid.UUID | None = None) -> RunListOut:  # fmt: skip
    return RunListOut(
        items=[_run(r) for r in await evals.list_runs(principal, dataset_id=dataset_id)]
    )


@router.get("/runs/{run_id}", response_model=RunDetailOut)
async def get_run(run_id: uuid.UUID, principal: Reader, evals: EvalsDep) -> JSONResponse:
    run, results = await evals.get_run(principal, run_id)
    body = RunDetailOut(**_run(run).model_dump(), results=[_result(r) for r in results])
    return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)


@router.post("/runs/{run_id}/cancel", response_model=RunOut)
async def cancel_run(run_id: uuid.UUID, principal: Writer, evals: EvalsDep,
                     meta: MetaDep) -> RunOut:  # fmt: skip
    return _run(await evals.cancel_run(principal, run_id, meta=meta))


async def _evaluation_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, EvaluationError) else EvaluationError()
    body = {
        "type": "about:blank", "title": err.title, "status": err.status, "detail": err.message,
        "code": err.code,
    }  # fmt: skip
    return JSONResponse(body, status_code=err.status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(EvaluationError, _evaluation_error)
