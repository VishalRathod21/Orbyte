from __future__ import annotations

import asyncio
from dataclasses import dataclass

from nexus.core.health import BrokerCheck, run_checks


@dataclass
class FakeCheck:
    name: str
    error: Exception | None = None
    delay: float = 0.0

    async def check(self) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error


async def test_all_healthy() -> None:
    report = await run_checks([FakeCheck("a"), FakeCheck("b")], timeout_seconds=1)
    assert report.ready
    assert [c.name for c in report.checks] == ["a", "b"]


async def test_failure_marks_not_ready_without_leaking_message() -> None:
    err = ConnectionError("could not connect to postgres://admin:hunter2@db")
    report = await run_checks([FakeCheck("ok"), FakeCheck("db", error=err)], timeout_seconds=1)
    assert not report.ready
    failed = next(c for c in report.checks if c.name == "db")
    assert failed.error == "ConnectionError"
    assert "hunter2" not in str(report)


async def test_hung_check_times_out_and_checks_run_concurrently() -> None:
    loop = asyncio.get_running_loop()
    start = loop.time()
    report = await run_checks(
        [FakeCheck("slow1", delay=5), FakeCheck("slow2", delay=5), FakeCheck("fast")],
        timeout_seconds=0.2,
    )
    elapsed = loop.time() - start
    assert elapsed < 1.0  # concurrent + bounded, not 10s sequential
    assert not report.ready
    assert {c.name: c.healthy for c in report.checks} == {
        "slow1": False,
        "slow2": False,
        "fast": True,
    }
    assert "timed out" in (report.checks[0].error or "")


async def test_broker_check_fails_for_unreachable_broker() -> None:
    check = BrokerCheck("amqp://guest:guest@127.0.0.1:1//", connect_timeout=0.5)
    report = await run_checks([check], timeout_seconds=3)
    assert not report.ready
