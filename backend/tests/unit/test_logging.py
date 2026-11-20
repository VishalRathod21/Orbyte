from __future__ import annotations

import json
import logging
from collections.abc import Iterator

import pytest

from nexus.core.config import LogFormat
from nexus.core.logging import bind_context, clear_context, configure_logging, get_logger


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    clear_context()
    configure_logging("WARNING", LogFormat.CONSOLE)


def test_json_logs_include_bound_context(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", LogFormat.JSON)
    bind_context(request_id="req-123")
    get_logger("nexus.test").info("something_happened", items=3)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["event"] == "something_happened"
    assert record["request_id"] == "req-123"
    assert record["items"] == 3
    assert record["level"] == "info"
    assert "timestamp" in record


def test_stdlib_loggers_are_rendered_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", LogFormat.JSON)
    logging.getLogger("alembic.runtime.migration").info("Running upgrade  -> 0001")
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["event"] == "Running upgrade  -> 0001"
    assert record["logger"] == "alembic.runtime.migration"


def test_level_filters_records(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING", LogFormat.JSON)
    get_logger("nexus.test").info("hidden")
    assert capsys.readouterr().out == ""
