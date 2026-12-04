"""Run coroutines from synchronous code (Celery tasks) on a long-lived event loop.

Why not ``asyncio.run`` per task? It creates and destroys a loop every call, so loop-bound
resources (SQLAlchemy async engine pools, redis.asyncio clients, aiobotocore sessions) cannot be
reused between tasks — every task would reconnect, and objects created on a previous loop raise
"attached to a different loop" errors.

Design:
- One event loop per (process, thread). Prefork children get a fresh loop after fork (detected via
  PID) and never touch the parent's loop; the ``threads`` pool gets a loop per thread.
- ``run`` refuses to execute inside an already-running loop (that would deadlock).
- Per-loop async shutdown callbacks (e.g. ``engine.dispose``) run when the runner is closed, then
  async generators and the default executor are shut down cleanly.
- ``threads`` pool (the ingest-worker, G2.3): task threads never run ``close`` themselves, so
  ``close_finished_threads`` closes, from the shutdown handler, the loops of task threads that have
  already exited. A finished thread's loop cannot be running, so closing it is safe; a live thread's
  loop is never touched.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from nexus.core.logging import get_logger

log = get_logger(__name__)
type ShutdownCallback = Callable[[], Awaitable[None]]


class _LoopState:
    __slots__ = ("callbacks", "loop", "pid", "thread")

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.thread = threading.current_thread()
        self.loop = asyncio.new_event_loop()
        self.callbacks: list[ShutdownCallback] = []


class AsyncRunner:
    def __init__(self) -> None:
        self._local = threading.local()
        self._states: list[_LoopState] = []  # every loop created in this process, for shutdown
        self._states_lock = threading.Lock()

    def _state(self) -> _LoopState:
        state: _LoopState | None = getattr(self._local, "state", None)
        if state is None or state.pid != os.getpid() or state.loop.is_closed():
            # New thread, freshly forked child (inherited state is unusable), or closed loop.
            state = _LoopState()
            self._local.state = state
            with self._states_lock:
                pid = os.getpid()
                self._states = [
                    s for s in self._states if s.pid == pid and not s.loop.is_closed()
                ] + [state]
        return state

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """The event loop bound to the current process/thread (created on first use)."""
        return self._state().loop

    def run[T](self, coro: Coroutine[Any, Any, T], *, timeout: float | None = None) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            coro.close()
            raise RuntimeError("AsyncRunner.run() cannot be called from a running event loop")

        state = self._state()
        asyncio.set_event_loop(state.loop)
        if timeout is not None:
            return state.loop.run_until_complete(asyncio.wait_for(coro, timeout))
        return state.loop.run_until_complete(coro)

    def add_shutdown_callback(self, callback: ShutdownCallback) -> None:
        """Register an async cleanup for the current process/thread loop (LIFO on close)."""
        self._state().callbacks.append(callback)

    def close(self) -> None:
        """Close the current process/thread loop after running its shutdown callbacks."""
        state: _LoopState | None = getattr(self._local, "state", None)
        if state is None or state.pid != os.getpid() or state.loop.is_closed():
            return
        try:
            self._close_state(state)
        finally:
            asyncio.set_event_loop(None)
            self._local.state = None

    def close_finished_threads(self) -> int:
        """Close the loops of this process's threads that have exited (``threads`` pool shutdown).

        Returns how many loops were closed. Loops of live threads, and running loops, are skipped.
        """
        pid = os.getpid()
        with self._states_lock:
            finished = [
                s
                for s in self._states
                if s.pid == pid
                and not s.thread.is_alive()
                and not s.loop.is_closed()
                and not s.loop.is_running()
            ]
        for state in finished:
            self._close_state(state)
        return len(finished)

    @staticmethod
    def _close_state(state: _LoopState) -> None:
        loop = state.loop
        try:
            for callback in reversed(state.callbacks):
                try:
                    loop.run_until_complete(callback())
                except Exception:  # best effort: keep closing the remaining resources
                    log.exception("async_runner_shutdown_callback_failed")
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            state.callbacks.clear()
            loop.close()


# Process-wide default runner used by Celery tasks.
runner = AsyncRunner()


def run_async[T](coro: Coroutine[Any, Any, T], *, timeout: float | None = None) -> T:
    return runner.run(coro, timeout=timeout)
