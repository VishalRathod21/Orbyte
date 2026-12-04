"""Trace correlation across the API and the workers (Phase 4, ADR-0043). No dependency.

Every API request gets a W3C trace id: the caller's, when it sends a valid ``traceparent``
header (a load balancer, a browser instrumentation, an upstream service), or a new random one.
It is bound to the structured-log context, so **every log line of the request carries
``trace_id``**, is returned in the response's ``traceparent`` header, and travels with the tenant
tasks the request publishes (a Celery message header), so the worker's log lines for that task
carry the same ``trace_id``. Searching logs for one trace id therefore shows a question's API
request, its model attempts and any tasks it caused.

This is correlation, not a tracing backend: no spans are exported. A deployment that wants span
timing in Jaeger, Tempo or another collector adds the OpenTelemetry SDK (see ADR-0043); the ids
used here are the same W3C format, so the two line up.

Trace ids are random and carry no tenant, user or content information.
"""

from __future__ import annotations

import re
import secrets
from typing import Any, Final

import structlog

TRACE_HEADER: Final = "traceparent"
CELERY_HEADER: Final = "nexus_trace_id"
_TRACEPARENT: Final = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_TRACE_ID: Final = re.compile(r"^[0-9a-f]{32}$")
_ZERO_TRACE: Final = "0" * 32
_ZERO_SPAN: Final = "0" * 16


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def trace_id_from(traceparent: str | None) -> str | None:
    """The trace id of a valid version-00 ``traceparent`` header, else None (W3C Trace Context)."""
    if not traceparent:
        return None
    match = _TRACEPARENT.match(traceparent.strip().lower())
    if match is None or match.group(1) == _ZERO_TRACE or match.group(2) == _ZERO_SPAN:
        return None
    return match.group(1)


def valid_trace_id(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and _TRACE_ID.match(value) and value != _ZERO_TRACE
        else None
    )


def traceparent(trace_id: str, span_id: str | None = None) -> str:
    return f"00-{trace_id}-{span_id or new_span_id()}-01"


def current_trace_id() -> str | None:
    """The trace id bound to the current log context, if any."""
    value: Any = structlog.contextvars.get_contextvars().get("trace_id")
    return valid_trace_id(value)


def task_headers() -> dict[str, str]:
    """Celery message headers that carry the current trace id to a worker (empty if none)."""
    trace = current_trace_id()
    return {CELERY_HEADER: trace} if trace else {}
