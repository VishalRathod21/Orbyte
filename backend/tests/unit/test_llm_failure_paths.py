"""G1.3 regression tests for four confirmed failure-path bugs (no I/O, no network).

1. A deeply nested JSON body is a malformed answer (502), not an unhandled RecursionError.
2. A status outside 100-599 is not an HTTP status: classified, never recorded or relayed.
3. A failing usage write never replaces the provider's own error, and never lets a successful
   inference be reported without its usage record.
4. ``Retry-After`` is never shortened; both standard forms are understood, nothing else is.
"""

from __future__ import annotations

import datetime as dt
import socket
from collections.abc import Callable
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from nexus.modules.gateway import errors
from nexus.modules.gateway import service as gateway_service
from nexus.modules.gateway.providers.base import (
    ChatProvider,
    ProviderError,
    ProviderInvalidStatusError,
    ProviderMalformedResponseError,
    ProviderNotSentError,
    ProviderRateLimitedError,
    ProviderResult,
    ProviderTimeoutError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from nexus.modules.gateway.providers.fake import FakeProvider
from nexus.modules.gateway.providers.openai_compatible import (
    MAX_RETRY_AFTER_SECONDS,
    parse_retry_after,
)
from tests.unit.test_llm_adapter import SECRET_PROMPT, _complete, _error, _ok
from tests.unit.test_llm_service import (
    OPTED_IN,
    Clock,
    ExternalStub,
    StubDb,
    _Result,
    cmd,
    make,
    user,
)

NOW = dt.datetime(2026, 11, 24, 12, 0, 0, tzinfo=dt.UTC)
DB_SECRET = "postgresql://nexus_app:hunter2@db/nexus"
FULLWIDTH_12 = chr(0xFF11) + chr(0xFF12)  # digits to str.isdigit(), but not ASCII 0-9


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class LogRecorder:
    """Replaces the service's logger, so capture does not depend on global logging state."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def _log(self, level: str, event: str, **fields: Any) -> None:
        self.events.append({"event": event, "log_level": level, **fields})

    def info(self, event: str, **fields: Any) -> None:
        self._log("info", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._log("warning", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self._log("error", event, **fields)


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorder = LogRecorder()
    monkeypatch.setattr(gateway_service, "log", recorder)
    return recorder.events


class FailingDb(StubDb):
    """A StubDb whose usage inserts fail when ``fail(row)`` says so."""

    def __init__(self, fail: Callable[[dict[str, Any]], bool], settings: Any = None) -> None:
        super().__init__(settings)
        self.fail = fail
        self.failed_writes = 0

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        if str(statement).startswith("INSERT INTO llm_usage_events") and self.fail(dict(params)):
            self.failed_writes += 1
            # A driver error typically carries the DSN or the statement parameters.
            raise RuntimeError(f"connection lost: {DB_SECRET} params={dict(params)}")
        return await super().execute(statement, params)


def always(_: dict[str, Any]) -> bool:
    return True


# ================================================================== 1. deeply nested JSON


@pytest.mark.parametrize(
    "body",
    [b"[" * 200_000, b'{"a":' * 100_000, b'{"choices":' + b"[" * 200_000],
    ids=["arrays", "objects", "inside-choices"],
)
async def test_deeply_nested_json_is_a_malformed_answer(body: bytes) -> None:
    err = await _error(lambda _: httpx.Response(200, content=body))
    assert type(err) is ProviderMalformedResponseError
    assert (err.error_class, err.http_status, err.sent) == ("malformed_response", 200, True)
    assert err.__cause__ is None
    assert "[[[" not in f"{err!s}{err!r}"  # the body is not carried on the error


async def test_deeply_nested_json_is_recorded_as_a_failed_attempt() -> None:
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderMalformedResponseError(http_status=200)])
    with pytest.raises(errors.ProviderFailedError) as exc:
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert (exc.value.status, exc.value.code) == (502, "provider_error")
    (row,) = db.rows
    assert (row["status"], row["error_class"], row["http_status"]) == (
        "failed", "malformed_response", 200,
    )  # fmt: skip
    assert len(groq.calls) == 1  # never retried


# ================================================================== 2. invalid upstream status


@pytest.mark.parametrize("status", [600, 601, 700, 999])
async def test_a_status_outside_100_599_is_rejected(status: int) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": {"message": SECRET_PROMPT}},
            headers={"retry-after": "5", "x-request-id": "req_7"},
        )

    err = await _error(handler)
    assert type(err) is ProviderInvalidStatusError
    assert err.error_class == "invalid_status"
    assert err.http_status is None  # the number is not a status: it is dropped
    assert err.retry_after is None
    assert err.sent is True  # the provider answered: never retried
    assert err.provider_request_id == "req_7"
    assert str(status) not in f"{err!s}{err!r}"
    assert SECRET_PROMPT not in f"{err!s}{err!r}"


@pytest.mark.parametrize(("status", "kind"), [(599, ProviderUnavailableError)])
async def test_the_upper_boundary_is_still_a_real_status(
    status: int, kind: type[ProviderError]
) -> None:
    err = await _error(lambda _: httpx.Response(status, json={}))
    assert type(err) is kind
    assert err.http_status == status


async def test_an_invalid_status_is_a_502_with_a_null_status_in_the_usage_row() -> None:
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderInvalidStatusError(), None])
    with pytest.raises(errors.ProviderFailedError) as exc:
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert (exc.value.status, exc.value.code) == (502, "provider_error")
    assert len(groq.calls) == 1
    (row,) = db.rows
    assert (row["status"], row["error_class"], row["http_status"], row["usage_source"]) == (
        "failed", "invalid_status", None, "unavailable",
    )  # fmt: skip


@pytest.mark.parametrize("status", [600, 999, 99, 0, -1, 100_000])
async def test_no_adapter_can_put_an_out_of_range_status_in_a_usage_row(status: int) -> None:
    """Defence in depth: whatever a provider adapter reports, the row holds 100-599 or NULL."""
    db = StubDb(dict(OPTED_IN))
    failing = ExternalStub("groq", [ProviderUnavailableError(http_status=status)])
    with pytest.raises(errors.ProviderFailedError):
        await make(db, {"groq": failing}).chat(user(), cmd("fast"), request_id="r")
    succeeding = ExternalStub("groq", [ProviderResult("ok", "stop", 1, 1, http_status=status)])
    await make(db, {"groq": succeeding}).chat(user(), cmd("fast"), request_id="r")
    assert [r["http_status"] for r in db.rows] == [None, None]
    assert [r["status"] for r in db.rows] == ["failed", "succeeded"]


@pytest.mark.parametrize("status", [100, 200, 429, 599])
async def test_in_range_statuses_are_recorded_unchanged(status: int) -> None:
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderUnavailableError(http_status=status)])
    with pytest.raises(errors.ProviderFailedError):
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert db.rows[0]["http_status"] == status


# ================================================================== 3. usage-write failures


async def test_a_failed_usage_write_does_not_mask_a_429(logs: list[dict[str, Any]]) -> None:
    db = FailingDb(always, dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderRateLimitedError(http_status=429, retry_after=86_400)])
    with pytest.raises(errors.ProviderRateLimitedResponseError) as exc:
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert (exc.value.status, exc.value.code) == (429, "provider_rate_limited")
    assert exc.value.retry_after == 86_400  # preserved, not lost with the write
    assert len(groq.calls) == 1  # and still never retried
    assert db.failed_writes == 1
    assert db.rows == []
    (event,) = [e for e in logs if e["event"] == "llm_usage_record_failed"]
    assert event["log_level"] == "error"
    assert (event["status"], event["error_class"], event["exc_type"]) == (
        "failed", "provider_rate_limited", "RuntimeError",
    )  # fmt: skip
    # Only the exception type is logged: no driver message, DSN, parameters or prompt.
    flat = repr(logs)
    assert DB_SECRET not in flat
    assert "hunter2" not in flat
    assert "params=" not in flat
    assert "quarterly" not in flat


async def test_a_failed_usage_write_does_not_cancel_the_one_permitted_retry() -> None:
    def first_attempt_only(row: dict[str, Any]) -> bool:
        return bool(row["attempt_no"] == 1)

    db, clock = FailingDb(first_attempt_only, dict(OPTED_IN)), Clock()
    groq = ExternalStub("groq", [ProviderNotSentError(), None])
    outcome = await make(db, {"groq": groq}, clock=clock).chat(user(), cmd("fast"), request_id="r")
    assert outcome.result.content.startswith("FAKE:")
    assert len(groq.calls) == 2  # the retry still happened
    assert clock.sleeps == [0.2]
    assert db.failed_writes == 1
    assert [(r["attempt_no"], r["status"]) for r in db.rows] == [(2, "succeeded")]


async def test_failed_usage_writes_never_add_a_third_attempt() -> None:
    db = FailingDb(always, dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderNotSentError(), ProviderNotSentError(), None])
    with pytest.raises(errors.ProviderUnreachableError):
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert len(groq.calls) == 2
    assert db.failed_writes == 2


@pytest.mark.parametrize(
    ("failure", "error", "status"),
    [
        (ProviderTimeoutError(), errors.ProviderTimeoutResponseError, 504),
        (ProviderTransportError(), errors.ProviderFailedError, 502),
        (ProviderUnavailableError(http_status=500), errors.ProviderFailedError, 502),
        (ProviderUnavailableError(http_status=503), errors.ProviderFailedError, 502),
        (ProviderMalformedResponseError(http_status=200), errors.ProviderFailedError, 502),
        (ProviderInvalidStatusError(), errors.ProviderFailedError, 502),
    ],
)
async def test_a_failed_usage_write_adds_no_retry_for_ambiguous_failures(
    failure: ProviderError, error: type[errors.GatewayError], status: int
) -> None:
    db, clock = FailingDb(always, dict(OPTED_IN)), Clock()
    groq = ExternalStub("groq", [failure, None])
    with pytest.raises(error) as exc:
        await make(db, {"groq": groq}, clock=clock).chat(user(), cmd("fast"), request_id="r")
    assert type(exc.value) is error
    assert exc.value.status == status
    assert len(groq.calls) == 1  # the unused second answer proves nothing was retried
    assert clock.sleeps == []
    assert db.failed_writes == 1


async def test_a_failed_usage_write_does_not_replace_an_unexpected_error() -> None:
    class Broken(FakeProvider):
        async def complete(self, request: Any, *, time_left: float) -> ProviderResult:
            raise ZeroDivisionError("the original bug")

    db = FailingDb(always)
    providers: dict[str, ChatProvider] = {"fake": Broken()}
    with pytest.raises(ZeroDivisionError, match="the original bug"):
        await make(db, providers).chat(user(), cmd(), request_id="r")
    assert db.failed_writes == 1


async def test_a_successful_answer_is_withheld_when_its_usage_record_fails(
    logs: list[dict[str, Any]],
) -> None:
    db = FailingDb(always, dict(OPTED_IN))
    groq = ExternalStub("groq", [ProviderResult("the secret answer", "stop", 5, 2), None])
    with pytest.raises(errors.UsageRecordingFailedError) as exc:
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    err = exc.value
    assert (err.status, err.code) == (500, "usage_recording_failed")
    assert err.detail == "The request could not be completed"
    assert err.retry_after is None
    assert err.__cause__ is None
    assert len(groq.calls) == 1  # the inference is not repeated to "fix" the bookkeeping
    assert db.rows == []
    (event,) = [e for e in logs if e["event"] == "llm_usage_record_failed"]
    assert (event["log_level"], event["status"], event["exc_type"]) == (
        "error", "succeeded", "RuntimeError",
    )  # fmt: skip
    flat = repr(logs) + repr(err) + str(err) + err.detail
    for secret in ("the secret answer", DB_SECRET, "hunter2", "params=", "quarterly"):
        assert secret not in flat


async def test_recording_still_works_after_a_failed_write() -> None:
    """One failed write does not poison the service: the next request records normally."""
    fail = {"on": True}
    db = FailingDb(lambda _: fail["on"], dict(OPTED_IN))
    service = make(db, {"groq": ExternalStub("groq")})
    with pytest.raises(errors.UsageRecordingFailedError):
        await service.chat(user(), cmd("fast"), request_id="r1")
    fail["on"] = False
    assert (await service.chat(user(), cmd("fast"), request_id="r2")).result.content
    assert [r["request_id"] for r in db.rows] == ["r2"]


# ================================================================== 4. Retry-After


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("0", 1), ("1", 1), ("2", 2), ("7.66", 8), (" 30 ", 30), ("\t30", 30),
        ("3600", 3600), ("3601", 3601), ("86400", 86_400), ("604800", 604_800),
        (str(MAX_RETRY_AFTER_SECONDS), MAX_RETRY_AFTER_SECONDS),
    ],
)  # fmt: skip
def test_numeric_retry_after_is_preserved_and_never_shortened(header: str, expected: int) -> None:
    assert parse_retry_after(header, now=NOW) == expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Tue, 24 Nov 2026 12:00:01 GMT", 1),
        ("Tue, 24 Nov 2026 12:02:00 GMT", 120),
        ("Tue, 24 Nov 2026 13:00:01 GMT", 3601),
        ("Wed, 25 Nov 2026 12:00:00 GMT", 86_400),
        ("Thu, 24 Dec 2026 12:00:00 GMT", 30 * 86_400),
        ("Tue, 24 Nov 2026 12:00:00 GMT", 1),  # now
        ("Tue, 24 Nov 2026 11:00:00 GMT", 1),  # already past
        ("Thu, 01 Jan 1970 00:00:00 GMT", 1),
    ],
)
def test_http_date_retry_after_becomes_seconds_from_now(header: str, expected: int) -> None:
    assert parse_retry_after(header, now=NOW) == expected


@pytest.mark.parametrize(
    "header",
    [
        None, "", " ", "soon", "-5", "+5", "5s", "7.66s", "2m59.56s", "1h", "PT5M", "1e3", "0x10",
        "1,000", "5 5", "5;url=x", "5\n", "5\r\n6", "5\x00", "inf", "nan", FULLWIDTH_12, ".5", "5.",
        "1234567890", "5.1234567",
        str(MAX_RETRY_AFTER_SECONDS + 1), "999999999",  # absurd waits are dropped, not shortened
        "Fri, 01 Jan 2027 00:00:00 GMT",  # more than the maximum ahead
        "Tue, 24 Nov 2026 12:02:00 +0000", "Tue, 24 Nov 2026 12:02:00 UTC",
        "Tue, 24 Nov 2026 12:02:00", "24 Nov 2026 12:02:00 GMT", "Tue 24 Nov 2026 12:02:00 GMT",
        "Tuesday, 24-Nov-26 12:02:00 GMT", "Tue Nov 24 12:02:00 2026", "2026-11-24T12:02:00Z",
        "Tue, 30 Feb 2026 12:00:00 GMT", "Tue, 24 Nov 2026 25:00:00 GMT",
        "Tue, 24 Nov 2026 12:61:00 GMT", "tue, 24 nov 2026 12:02:00 gmt",
        "Tue, 24 Nov 2026 12:02:00 GMT; 5", "Tue, 24 Nov 2026 12:02:00 GMT\n",
    ],
)  # fmt: skip
def test_malformed_or_non_standard_retry_after_is_dropped(header: str | None) -> None:
    assert parse_retry_after(header, now=NOW) is None


@pytest.mark.parametrize("seconds", [3600, 3601, 86_400])
async def test_adapter_and_service_pass_long_waits_through(seconds: int) -> None:
    err = await _error(
        lambda _: httpx.Response(429, json={}, headers={"retry-after": str(seconds)})
    )
    assert isinstance(err, ProviderRateLimitedError)
    assert err.retry_after == seconds
    db = StubDb(dict(OPTED_IN))
    groq = ExternalStub("groq", [err])
    with pytest.raises(errors.ProviderRateLimitedResponseError) as exc:
        await make(db, {"groq": groq}).chat(user(), cmd("fast"), request_id="r")
    assert exc.value.retry_after == seconds


async def test_adapter_reads_an_http_date_against_the_real_clock() -> None:
    when = dt.datetime.now(dt.UTC).replace(microsecond=0) + dt.timedelta(seconds=120)
    header = format_datetime(when, usegmt=True)
    err = await _error(lambda _: httpx.Response(429, json={}, headers={"retry-after": header}))
    assert isinstance(err, ProviderRateLimitedError)
    assert err.retry_after is not None
    assert 115 <= err.retry_after <= 121


async def test_retry_after_is_only_read_on_429() -> None:
    err = await _error(lambda _: httpx.Response(503, json={}, headers={"retry-after": "30"}))
    assert type(err) is ProviderUnavailableError
    assert err.retry_after is None
    ok = await _complete(lambda _: httpx.Response(200, json=_ok(), headers={"retry-after": "30"}))
    assert ok.content == "hi"
