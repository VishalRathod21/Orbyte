"""Liveness and readiness probes (K8s-compatible semantics)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from nexus import __version__
from nexus.api.deps import ContainerDep
from nexus.core.health import run_checks

router = APIRouter(tags=["ops"])


class LivenessResponse(BaseModel):
    status: Literal["alive"] = "alive"
    version: str = __version__


class CheckModel(BaseModel):
    healthy: bool
    latency_ms: float
    error: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, CheckModel]


@router.get("/healthz", response_model=LivenessResponse)
async def healthz() -> LivenessResponse:
    """Liveness: the process is up and serving. Never checks dependencies, so a database outage
    does not make an orchestrator restart healthy API processes."""
    return LivenessResponse()


@router.get(
    "/readyz",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def readyz(container: ContainerDep, response: Response) -> ReadinessResponse:
    """Readiness: database, Redis and broker are reachable. 503 removes the instance from load
    balancing without restarting it."""
    report = await run_checks(
        container.health_checks, timeout_seconds=container.settings.readiness_timeout_seconds
    )
    if not report.ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ready" if report.ready else "not_ready",
        checks={
            c.name: CheckModel(healthy=c.healthy, latency_ms=c.latency_ms, error=c.error)
            for c in report.checks
        },
    )
