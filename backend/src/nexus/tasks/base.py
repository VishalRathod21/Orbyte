"""Bridges async application code into Celery's synchronous task model.

Usage::

    @async_task(name="nexus.knowledge.ingest")  # queue chosen by task_routes in nexus.worker
    async def ingest(document_id: str, tenant_id: str) -> None:
        container = await worker_container()
        ...

Each worker process (and thread, for the ``threads`` pool) runs all of its tasks on one long-lived
event loop via :data:`nexus.core.async_runner.runner`, so connection pools are reused across tasks.
"""

from __future__ import annotations

import asyncio
import functools
import weakref
from collections.abc import Callable, Coroutine
from typing import Any, ParamSpec, TypeVar

from celery import current_app, shared_task

from nexus.core.async_runner import runner
from nexus.core.config import Settings, get_settings
from nexus.core.container import Container

P = ParamSpec("P")
R = TypeVar("R")

_containers: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Container] = (
    weakref.WeakKeyDictionary()
)
_container_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def async_task(
    *, name: str, **options: Any
) -> Callable[[Callable[P, Coroutine[Any, Any, R]]], Any]:
    """Register an ``async def`` as a Celery task executed on the per-process event loop.

    Tasks are registered with ``shared_task`` so they bind to whichever Celery app is configured
    (production app or a test app). A task ``name`` is mandatory: names are a wire contract with
    already-queued messages and must not change when code is moved.
    """

    def decorator(fn: Callable[P, Coroutine[Any, Any, R]]) -> Any:
        @functools.wraps(fn)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            return runner.run(fn(*args, **kwargs))

        return shared_task(name=name, **options)(sync_wrapper)

    return decorator


def _current_settings() -> Settings:
    """Settings of the Celery app executing the current task (falls back to the environment)."""
    settings: Settings | None = getattr(current_app, "nexus_settings", None)
    return settings or get_settings()


async def worker_container(settings: Settings | None = None) -> Container:
    """Return the Container bound to the current event loop, creating it on first use.

    The container is disposed by the runner's shutdown callbacks when the worker process exits.
    """
    loop = asyncio.get_running_loop()
    lock = _container_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        container = _containers.get(loop)
        if container is None:
            container = await Container.create(settings or _current_settings())
            _containers[loop] = container
            runner.add_shutdown_callback(container.aclose)
    return container
