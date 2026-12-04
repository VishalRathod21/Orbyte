"""``POST /v1/rag/query``: ask a question about the workspace's documents (task G2.4, ADR-0027).

Session or API key. ``documents:read`` is required to retrieve; generating an answer
(``mode = "answer"``, the default) also requires ``chat:use``. The request schema is strict:
unknown fields are refused, so tenant ids, document ids, chunk ids or vector filters can't be
supplied; the scope is always the caller's workspace.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nexus.core.security.authorization import AuthorizationDenied, authorize
from nexus.core.security.principal import Principal
from nexus.modules.documents.retrieval import MAX_QUERY_CHARS
from nexus.modules.identity.deps import IdentityDep, MetaDep, require
from nexus.modules.identity.errors import ForbiddenError
from nexus.modules.rag.errors import RagError
from nexus.modules.rag.service import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    AnswerStatus,
    NotGeneratedReason,
    RagQuery,
    RagResult,
    RagService,
)

router = APIRouter(prefix="/v1/rag", tags=["rag"])


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    # "retrieve": excerpts and citations only, no model call.
    mode: Literal["answer", "retrieve"] = "answer"
    # An operator-defined gateway alias; default NEXUS_RAG_MODEL_ALIAS.
    model: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,63}$")

    @field_validator("question")
    @classmethod
    def _check_question(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the question is empty")
        if "\x00" in value:
            raise ValueError("the question contains a NUL character")
        return value


class UsageOut(BaseModel):
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    source: Literal["provider_reported", "unavailable"]


class GenerationOut(BaseModel):
    id: uuid.UUID  # the gateway's usage event id
    model: str
    provider: str
    provider_model: str
    external: bool
    finish_reason: str
    usage: UsageOut
    latency_ms: int


class AnswerOut(BaseModel):
    status: AnswerStatus
    text: str | None
    reason: NotGeneratedReason | None
    generation: GenerationOut | None
    # Cited sentences whose cited sources do not contain most of their words (G2.8). A warning
    # to check those sentences, not a verdict; the text is returned unchanged.
    unsupported_sentences: list[str]


class CitationOut(BaseModel):
    label: str
    document_id: uuid.UUID
    filename: str
    document_url: str
    chunk_id: uuid.UUID
    chunk_index: int
    # Offsets into the document's normalized text (BOM removed, line endings as \n).
    char_start: int
    char_end: int
    excerpt: str  # the first characters of the chunk, which starts at char_start
    score: float
    cited: bool
    # What Nexus did to this source's text before the model saw it (G2.8):
    # "instructions_withheld" (instruction-like sentences were not shown), "superseded".
    flags: list[str]
    # The document's ingestion-time trust level (G2.10): clean, flagged (instruction-like text
    # found, not reviewed), approved (a reviewer accepted it) or unscreened (ingested before
    # G2.10). Quarantined documents are never cited. Query-time screening applies to all.
    document_trust: Literal["clean", "flagged", "approved", "unscreened"]
    # How this passage was found (G3.5 follow-up). hop 1 = by the question; hop 2 = by a sentence
    # of a passage found first. found_by "semantic": vector search, `score` is a cosine
    # similarity; "lexical": the passage contains the query's exact words, `score` is the share of
    # the query's weighted words it contains. Passages after the first `limit` are linked
    # additions (at most three).
    hop: int = 1
    found_by: Literal["semantic", "lexical"] = "semantic"


class RetrievalOut(BaseModel):
    embedding_model: str
    limit: int
    candidates: int
    used: int


class QueryResponse(BaseModel):
    request_id: str
    answer: AnswerOut
    citations: list[CitationOut]
    retrieval: RetrievalOut


def get_rag(request: Request) -> RagService:
    service: RagService = request.app.state.rag
    return service


RagDep = Annotated[RagService, Depends(get_rag)]
Reader = Annotated[Principal, Depends(require("documents:read", allow_api_key=True))]


def _response(result: RagResult, request_id: str) -> QueryResponse:
    outcome = result.answer.outcome
    generation = None
    if outcome is not None:
        res, route = outcome.result, outcome.route
        reported = res.input_tokens is not None and res.output_tokens is not None
        generation = GenerationOut(
            id=outcome.id,
            model=route.alias,
            provider=route.provider,
            provider_model=route.model,
            external=route.external,
            finish_reason=res.finish_reason,
            usage=UsageOut(
                input_tokens=res.input_tokens,
                output_tokens=res.output_tokens,
                total_tokens=(res.input_tokens or 0) + (res.output_tokens or 0)
                if reported
                else None,
                source="provider_reported" if reported else "unavailable",
            ),
            latency_ms=outcome.latency_ms,
        )
    return QueryResponse(
        request_id=request_id,
        answer=AnswerOut(
            status=result.answer.status,
            text=result.answer.text,
            reason=result.answer.reason,
            generation=generation,
            unsupported_sentences=list(result.answer.unsupported_sentences),
        ),
        citations=[
            CitationOut(
                label=c.label,
                document_id=c.chunk.document_id,
                filename=c.chunk.filename,
                document_url=f"/v1/documents/{c.chunk.document_id}",
                chunk_id=c.chunk.chunk_id,
                chunk_index=c.chunk.chunk_index,
                char_start=c.chunk.char_start,
                char_end=c.chunk.char_end,
                excerpt=c.excerpt,
                score=c.chunk.score,
                cited=c.cited,
                flags=list(c.flags),
                document_trust=c.chunk.trust_level,
                hop=c.chunk.hop,
                found_by=c.chunk.found_by,
            )
            for c in result.citations
        ],
        retrieval=RetrievalOut(
            embedding_model=result.embedding_model,
            limit=result.limit,
            candidates=result.candidates,
            used=len(result.citations),
        ),
    )


@router.post("/query", response_model=QueryResponse)
async def query(
    body: QueryRequest,
    request: Request,
    *,
    principal: Reader,
    rag: RagDep,
    identity: IdentityDep,
    meta: MetaDep,
) -> JSONResponse:
    if body.mode == "answer":
        try:
            authorize(principal, "chat:use", allow_api_key=True)
        except AuthorizationDenied as exc:
            await identity.record_denial(principal, "chat:use", meta, reason=exc.reason.value)
            raise ForbiddenError() from None
    request_id = getattr(request.state, "request_id", None) or uuid.uuid4().hex
    result = await rag.query(
        principal,
        RagQuery(question=body.question, limit=body.limit, mode=body.mode, model=body.model),
        request_id=request_id,
    )
    response = _response(result, request_id)
    # Document text and answers are tenant content: never cached by intermediaries.
    return JSONResponse(response.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


async def _rag_error(_: Request, exc: Exception) -> JSONResponse:
    err = exc if isinstance(exc, RagError) else RagError()
    body = {
        "type": "about:blank",
        "title": err.title,
        "status": err.status,
        "detail": err.detail,
        "code": err.code,
    }
    return JSONResponse(body, status_code=err.status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.add_exception_handler(RagError, _rag_error)
