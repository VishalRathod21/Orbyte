"""System tasks used for liveness of the async pipeline and operational diagnostics."""

from __future__ import annotations

import asyncio
import os
import socket
from datetime import UTC, datetime
from typing import Any

from nexus.core.health import run_checks
from nexus.tasks.base import async_task, worker_container


@async_task(name="nexus.system.ping")
async def ping(echo: str | None = None) -> dict[str, Any]:
    """Round-trip check: API/beat -> RabbitMQ -> worker (async runner) -> Redis result backend."""
    await asyncio.sleep(0)
    return {
        "pong": True,
        "echo": echo,
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "ts": datetime.now(UTC).isoformat(),
    }


@async_task(name="nexus.system.dependency_check")
async def dependency_check() -> dict[str, Any]:
    """Run readiness checks from inside a worker using the worker's own container."""
    container = await worker_container()
    report = await run_checks(
        container.health_checks, timeout_seconds=container.settings.readiness_timeout_seconds
    )
    return {
        "ready": report.ready,
        "checks": {c.name: {"healthy": c.healthy, "error": c.error} for c in report.checks},
    }
