"""``/v1/agents`` and ``/v1/agent-runs`` (Phase 5, ADR-0044). User sessions only.

* ``GET /v1/agents``, ``GET /v1/agents/{id}``: ``agents:read``.
* ``POST /v1/agents``, ``PATCH /v1/agents/{id}``: ``agents:manage``.
* ``POST /v1/agents/{id}/runs``: ``agents:run``, ``documents:read`` and ``chat:use``. Answers
  ``202`` with the queued run (``200`` with the earlier run when an ``Idempotency-Key`` header
  repeats one); the run executes in a worker.
* ``GET /v1/agent-runs``, ``GET /v1/agent-runs/{id}``, ``GET /v1/agent-runs/{id}/events``,
  ``POST /v1/agent-runs/{id}/cancel``: ``agents:read``. A member sees their own runs; managers
  (``agents:manage``) see every run of the workspace. Anyone else's run is "not found".

``GET /v1/agent-runs/{id}/events`` returns the run's events after ``after`` (a sequence number).
With ``Accept: text/event-stream`` it streams them as Server-Sent Events (``event: <type>``,
``id: <seq>``) until the run finishes, then sends ``event: end`` with the final run.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nexus.core.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from nexus.core.security.authorization import AuthorizationDenied, authorize
from nexus.core.security.principal import Principal
from nexus.modules.agents.config import TEMPLATES
from nexus.modules.agents.errors import AgentError
from nexus.modules.agents.repository import AgentRow, EventRow, RunRow
from nexus.modules.agents.service import AgentService
from nexus.modules.documents.repository import shown_citation
from nexus.modules.documents.retrieval import MAX_QUERY_CHARS
from nexus.modules.identity.deps import IdentityDep, MetaDep, require
from nexus.modules.identity.errors import ForbiddenError

router = APIRouter(tags=["agents"])

NO_STORE: Final = {"Cache-Control": "no-store"}
STREAM_POLL_SECONDS: Final = 0.5
MAX_STREAM_SECONDS: Final = 1200
_KEY_PATTERN: Final = r"^[A-Za-z0-9._:-]{1,128}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _clean(value: str | None, what: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in cleaned):
        raise ValueError(f"the {what} contains a control character")
    return cleaned


def _one_line(value: str) -> str:
    cleaned = _clean(value, "name") or ""
    if not cleaned or "\n" in cleaned or "\t" in cleaned:
        raise ValueError("the name must be one non-empty line")
    return cleaned


class AgentIn(_Strict):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    template: Literal["rag_qa", "tool_loop"]
    config: dict[str, Any] = Field(default_factory=dict)

    _name = field_validator("name")(lambda cls, v: _one_line(v))

    _description = field_validator("description")(lambda cls, v: _clean(v, "description"))


class AgentPatch(_Strict):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    config: dict[str, Any] | None = None
    enabled: bool | None = None

    _name = field_validator("name")(lambda cls, v: None if v is None else _one_line(v))

    _description = field_validator("description")(lambda cls, v: _clean(v, "description"))


class RunIn(_Strict):
    input: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)

    @field_validator("input")
    @classmethod
    def _input(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the input is empty")
        if "\x00" in value:
            raise ValueError("the input contains a NUL character")
        return value


class AgentOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    template: str
    config: dict[str, Any]
    enabled: bool
    version: int
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class AgentListOut(BaseModel):
    items: list[AgentOut]
    templates: list[str]


class RunOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    agent_version: int
    status: str
    input: str
    # On success: {"status", "answer", "unsupported_sentences", "citations", "tool_calls"}.
    # Citations carry metadata and a document link, never passage text.
    output: dict[str, Any] | None
    error_code: str | None
    step_count: int
    tool_calls: int
    cancel_requested: bool
    created_by: uuid.UUID
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    deadline_at: datetime | None


class RunPageOut(BaseModel):
    items: list[RunOut]
    next_cursor: str | None


class EventOut(BaseModel):
    seq: int
    type: str
    payload: dict[str, Any]
    created_at: datetime


class EventsOut(BaseModel):
    run: RunOut
    events: list[EventOut]


def _agent_out(row: AgentRow) -> AgentOut:
    return AgentOut(
        id=row.id, name=row.name, description=row.description, template=row.template,
        config=row.config, enabled=row.enabled, version=row.version, created_by=row.created_by,
        created_at=row.created_at, updated_at=row.updated_at,
    )  # fmt: skip


def _run_out(row: RunRow, states: Mapping[str, str] | None = None) -> RunOut:
    output = row.output
    if output is not None:
        output = {
            **output,
            "citations": [
                {
                    **shown_citation(c, state),
                    "document_url": f"/v1/documents/{c['document_id']}",
                    # Milestone 4 (E-1): available | deleted | quarantined | unavailable;
                    # Milestone 4.1: purged
                    "availability": state,
                }
                for c in output.get("citations", [])
                for state in [(states or {}).get(str(c["document_id"]), "unavailable")]
            ],
        }
    return RunOut(
        id=row.id, agent_id=row.agent_id, agent_version=row.agent_version, status=row.status,
        input=row.input, output=output, error_code=row.error_code, step_count=row.step_count,
        tool_calls=row.tool_calls, cancel_requested=row.cancel_requested,
        created_by=row.created_by, created_at=row.created_at, started_at=row.started_at,
        finished_at=row.finished_at, deadline_at=row.deadline_at,
    )  # fmt: skip


def _event_out(row: EventRow) -> EventOut:
    return EventOut(seq=row.seq, type=row.type, payload=row.payload, created_at=row.created_at)


def get_agents(request: Request) -> AgentService:
    service: AgentService = request.app.state.agents
    return service


AgentsDep = Annotated[AgentService, Depends(get_agents)]
Reader = Annotated[Principal, Depends(require("agents:read"))]
Manager = Annotated[Principal, Depends(require("agents:manage"))]
Runner = Annotated[Principal, Depends(require("agents:run"))]


async def _require_also(principal: Principal, identity: Any, meta: Any, *perms: str) -> None:
    for permission in perms:
        try:
            authorize(principal, permission, allow_api_key=False)
        except AuthorizationDenied as exc:
            await identity.record_denial(principal, permission, meta, reason=exc.reason.value)
            raise ForbiddenError() from None


# ----------------------------------------------------------------------------- agents


@router.get("/v1/agents", response_model=AgentListOut)
async def list_agents(principal: Reader, agents: AgentsDep) -> AgentListOut:
    rows = await agents.list_agents(principal)
    return AgentListOut(items=[_agent_out(r) for r in rows], templates=list(TEMPLATES))


@router.post("/v1/agents", response_model=AgentOut, status_code=status.HTTP_201_CREATED)
async def create_agent(
    body: AgentIn, principal: Manager, agents: AgentsDep, meta: MetaDep
) -> AgentOut:
    row = await agents.create_agent(
        principal, name=body.name, description=body.description or "", template=body.template,
        config=body.config, meta=meta,
    )  # fmt: skip
    return _agent_out(row)


@router.get("/v1/agents/{agent_id}", response_model=AgentOut)
async def get_agent(agent_id: uuid.UUID, principal: Reader, agents: AgentsDep) -> AgentOut:
    return _agent_out(await agents.get_agent(principal, agent_id))


@router.patch("/v1/agents/{agent_id}", response_model=AgentOut)
async def update_agent(
    agent_id: uuid.UUID, body: AgentPatch, principal: Manager, agents: AgentsDep, meta: MetaDep
) -> AgentOut:
    row = await agents.update_agent(
        principal, agent_id, name=body.name, description=body.description, config=body.config,
        enabled=body.enabled, meta=meta,
    )  # fmt: skip
    return _agent_out(row)


@router.post(
    "/v1/agents/{agent_id}/runs", response_model=RunOut, status_code=status.HTTP_202_ACCEPTED
)
async def start_run(  # noqa: PLR0917 - request, auth and services
    agent_id: uuid.UUID,
    body: RunIn,
    principal: Runner,
    agents: AgentsDep,
    identity: IdentityDep,
    meta: MetaDep,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", pattern=_KEY_PATTERN)
    ] = None,
) -> JSONResponse:
    await _require_also(principal, identity, meta, "documents:read", "chat:use")
    started = await agents.start_run(
        principal, agent_id, input_text=body.input, idempotency_key=idempotency_key, meta=meta
    )
    return JSONResponse(
        _run_out(started.run).model_dump(mode="json"),
        status_code=status.HTTP_202_ACCEPTED if started.created else status.HTTP_200_OK,
        headers={**NO_STORE, "Location": f"/v1/agent-runs/{started.run.id}"},
    )


# ----------------------------------------------------------------------------- runs


@router.get("/v1/agent-runs", response_model=RunPageOut)
async def list_runs(
    principal: Reader,
    agents: AgentsDep,
    agent_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> JSONResponse:
    page = await agents.list_runs(principal, agent_id=agent_id, limit=limit, cursor=cursor)
    states = await agents.citation_states(principal, page.items)
    body = RunPageOut(items=[_run_out(r, states) for r in page.items], next_cursor=page.next_cursor)
    return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)


@router.get("/v1/agent-runs/{run_id}", response_model=RunOut)
async def get_run(run_id: uuid.UUID, principal: Reader, agents: AgentsDep) -> JSONResponse:
    run = await agents.get_run(principal, run_id)
    states = await agents.citation_states(principal, [run])
    return JSONResponse(_run_out(run, states).model_dump(mode="json"), headers=NO_STORE)


@router.post("/v1/agent-runs/{run_id}/cancel", response_model=RunOut)
async def cancel_run(
    run_id: uuid.UUID, principal: Reader, agents: AgentsDep, meta: MetaDep
) -> JSONResponse:
    run = await agents.cancel_run(principal, run_id, meta=meta)
    states = await agents.citation_states(principal, [run])
    return JSONResponse(_run_out(run, states).model_dump(mode="json"), headers=NO_STORE)


def _sse(name: str, data: Any, seq: int | None = None) -> bytes:
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


@router.get("/v1/agent-runs/{run_id}/events", response_model=EventsOut)
async def run_events(  # noqa: PLR0917 - request, auth and query
    run_id: uuid.UUID,
    request: Request,
    principal: Reader,
    agents: AgentsDep,
    after: Annotated[int, Query(ge=0, le=100_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> Any:
    run, rows = await agents.events(principal, run_id, after=after, limit=limit)
    if "text/event-stream" not in request.headers.get("accept", ""):
        states = await agents.citation_states(principal, [run])
        body = EventsOut(run=_run_out(run, states), events=[_event_out(r) for r in rows])
        return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)

    async def stream() -> AsyncIterator[bytes]:
        nonlocal run, rows
        cursor = after
        started = time.monotonic()
        while True:
            for row in rows:
                cursor = row.seq
                yield _sse(row.type, _event_out(row).model_dump(mode="json"), row.seq)
            full = len(rows) >= limit  # more events may be waiting: fetch again at once
            if (run.finished and not full) or time.monotonic() - started > MAX_STREAM_SECONDS:
                break
            if await request.is_disconnected():
                return
            if not full:
                await asyncio.sleep(STREAM_POLL_SECONDS)
            run, rows = await agents.events(principal, run_id, after=cursor, limit=limit)
        states = await agents.citation_states(principal, [run])
        yield _sse("end", _run_out(run, states).model_dump(mode="json"))

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={**NO_STORE, "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


async def _agent_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, AgentError) else AgentError()
    body = {
        "type": "about:blank", "title": err.title, "status": err.status, "detail": err.message,
        "code": err.code,
    }  # fmt: skip
    headers = {"Retry-After": str(err.retry_after)} if err.retry_after else None
    return JSONResponse(
        body, status_code=err.status, media_type="application/problem+json", headers=headers
    )


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(AgentError, _agent_error)
