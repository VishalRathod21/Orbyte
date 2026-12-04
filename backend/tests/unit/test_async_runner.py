from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import AsyncIterator, Iterator

import pytest

from nexus.core.async_runner import AsyncRunner


@pytest.fixture
def runner() -> Iterator[AsyncRunner]:
    r = AsyncRunner()
    yield r
    r.close()


def test_runs_coroutine_and_returns_value(runner: AsyncRunner) -> None:
    async def add(a: int, b: int) -> int:
        await asyncio.sleep(0)
        return a + b

    assert runner.run(add(2, 3)) == 5


def test_propagates_exceptions(runner: AsyncRunner) -> None:
    async def boom() -> None:
        raise ValueError("bad input")

    with pytest.raises(ValueError, match="bad input"):
        runner.run(boom())
    # the loop is still usable after a failed task
    assert runner.run(asyncio.sleep(0, result="ok")) == "ok"


def test_reuses_same_loop_across_calls(runner: AsyncRunner) -> None:
    async def current() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    assert runner.run(current()) is runner.run(current())


def test_loop_bound_resource_survives_between_calls(runner: AsyncRunner) -> None:
    """A resource created in one task (like a connection pool) is usable in the next."""
    holder: dict[str, asyncio.Queue[int]] = {}

    async def create() -> None:
        holder["q"] = asyncio.Queue()
        await holder["q"].put(42)

    async def use() -> int:
        return await holder["q"].get()

    runner.run(create())
    assert runner.run(use()) == 42


def test_refuses_to_run_inside_running_loop(runner: AsyncRunner) -> None:
    async def nested() -> None:
        inner = asyncio.sleep(0)
        runner.run(inner)

    with pytest.raises(RuntimeError, match="running event loop"):
        asyncio.run(nested())


def test_timeout(runner: AsyncRunner) -> None:
    with pytest.raises(TimeoutError):
        runner.run(asyncio.sleep(5), timeout=0.05)


def test_new_loop_after_fork(runner: AsyncRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    parent_loop = runner.loop
    real_pid = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real_pid + 1)  # simulate a prefork child
    child_loop = runner.loop
    assert child_loop is not parent_loop
    assert runner.run(asyncio.sleep(0, result="child")) == "child"
    runner.close()
    monkeypatch.setattr(os, "getpid", lambda: real_pid)
    parent_loop.close()


def test_separate_loop_per_thread(runner: AsyncRunner) -> None:
    loops: dict[str, asyncio.AbstractEventLoop] = {}

    async def current() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    def worker() -> None:
        loops["thread"] = runner.run(current())
        runner.close()

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    loops["main"] = runner.run(current())
    assert loops["thread"] is not loops["main"]


def test_close_runs_shutdown_callbacks_lifo_and_closes_loop() -> None:
    runner = AsyncRunner()
    calls: list[str] = []

    async def first() -> None:
        calls.append("first")

    async def failing() -> None:
        calls.append("failing")
        raise RuntimeError("cleanup failed")

    async def last() -> None:
        calls.append("last")

    runner.add_shutdown_callback(first)
    runner.add_shutdown_callback(failing)
    runner.add_shutdown_callback(last)
    loop = runner.loop
    runner.close()
    assert calls == ["last", "failing", "first"]  # a failing callback doesn't stop the rest
    assert loop.is_closed()
    # runner is reusable after close (fresh loop)
    assert runner.run(asyncio.sleep(0, result=1)) == 1
    runner.close()


def test_close_shuts_down_async_generators() -> None:
    runner = AsyncRunner()
    finalized: list[bool] = []

    async def agen() -> AsyncIterator[int]:
        try:
            yield 1
            yield 2
        finally:
            finalized.append(True)

    async def partially_consume() -> int:
        g = agen()
        holder.append(g)
        return await g.__anext__()

    holder: list[object] = []
    assert runner.run(partially_consume()) == 1
    runner.close()
    assert finalized == [True]


def test_close_finished_threads_closes_only_loops_of_exited_threads() -> None:
    """threads pool shutdown (G2.3): a finished task thread's loop and resources are closed; a live
    thread's loop is left alone."""
    local_runner = AsyncRunner()
    closed: list[str] = []
    release = threading.Event()
    started = threading.Event()

    def task(name: str, wait: bool) -> None:
        async def cleanup() -> None:
            closed.append(name)

        local_runner.run(asyncio.sleep(0))
        local_runner.add_shutdown_callback(cleanup)
        started.set()
        if wait:
            release.wait(10)

    done = threading.Thread(target=task, args=("done", False))
    done.start()
    done.join()
    started.clear()
    alive = threading.Thread(target=task, args=("alive", True))
    alive.start()
    started.wait(10)
    try:
        assert local_runner.close_finished_threads() == 1
        assert closed == ["done"]
        assert local_runner.close_finished_threads() == 0  # idempotent
    finally:
        release.set()
        alive.join()
    assert local_runner.close_finished_threads() == 1
    assert closed == ["done", "alive"]
