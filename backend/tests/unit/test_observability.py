"""Phase 4: the metrics registry and trace correlation (no I/O)."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from nexus.core.metrics import Registry
from nexus.core.tracing import (
    current_trace_id,
    new_trace_id,
    task_headers,
    trace_id_from,
    traceparent,
    valid_trace_id,
)


def test_counters_gauges_and_histograms_render_in_the_prometheus_format() -> None:
    r = Registry()
    hits = r.counter("x_requests_total", "Requests.", ("route", "status"))
    hits.inc(route="/a", status="2xx")
    hits.inc(2, route="/a", status="2xx")
    level = r.gauge("x_level", "Level.")
    level.set(3)
    level.add(-1)
    duration = r.histogram("x_seconds", "Duration.", ("route",), buckets=(0.1, 1))
    duration.observe(0.05, route="/a")
    duration.observe(0.5, route="/a")
    duration.observe(5, route="/a")
    text = r.render()
    assert "# TYPE x_requests_total counter" in text
    assert 'x_requests_total{route="/a",status="2xx"} 3' in text
    assert "x_level 2" in text
    assert 'x_seconds_bucket{route="/a",le="0.1"} 1' in text
    assert 'x_seconds_bucket{route="/a",le="1"} 2' in text
    assert 'x_seconds_bucket{route="/a",le="+Inf"} 3' in text
    assert 'x_seconds_count{route="/a"} 3' in text
    assert 'x_seconds_sum{route="/a"} 5.55' in text
    assert text.endswith("\n")


def test_label_values_are_escaped_and_label_sets_are_checked() -> None:
    r = Registry()
    c = r.counter("y_total", "Y.", ("name",))
    c.inc(name='a"b\\c\nd')
    assert 'y_total{name="a\\"b\\\\c\\nd"} 1' in r.render()
    with pytest.raises(ValueError, match="labels must be exactly"):
        c.inc(other="x")
    with pytest.raises(ValueError, match="only goes up"):
        c.inc(-1, name="x")
    with pytest.raises(ValueError, match="redefined differently"):
        r.gauge("y_total", "Y.")
    assert r.counter("y_total", "Y.", ("name",)) is c  # same definition: same metric


def test_a_runaway_label_set_is_capped_and_a_failing_collector_never_breaks_the_scrape() -> None:
    r = Registry()
    c = r.counter("z_total", "Z.", ("id",))
    for i in range(2500):
        c.inc(id=str(i))
    assert r.render().count("z_total{") == 2000

    def broken() -> dict[tuple[str, ...], float]:
        raise RuntimeError("broker down")

    r.gauge("q_depth", "Q.", ("queue",), collect=broken)
    assert "# TYPE q_depth gauge" in r.render()


def test_recording_is_thread_safe() -> None:
    r = Registry()
    c = r.counter("t_total", "T.")

    def work() -> None:
        for _ in range(1000):
            c.inc()

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert c.value() == 8000


def test_the_platform_metrics_carry_no_tenant_or_user_labels() -> None:
    from nexus.core import metrics

    for metric in metrics.REGISTRY._metrics.values():
        for label in metric.labelnames:
            assert not any(word in label for word in ("tenant", "user", "document", "request"))


# ================================================================== tracing


def test_a_valid_traceparent_is_adopted_and_anything_else_replaced() -> None:
    trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    assert trace_id_from(f"00-{trace}-00f067aa0ba902b7-01") == trace
    assert trace_id_from(f"00-{trace.upper()}-00f067aa0ba902b7-01") == trace
    for bad in (
        None, "", "garbage", f"01-{trace}-00f067aa0ba902b7-01",  # unknown version
        f"00-{'0' * 32}-00f067aa0ba902b7-01",  # all-zero trace id
        f"00-{trace}-{'0' * 16}-01",  # all-zero span id
        f"00-{trace}-00f067aa0ba902b7-01\nX-Injected: 1",
    ):  # fmt: skip
        assert trace_id_from(bad) is None


def test_new_ids_and_the_response_header_have_the_w3c_shape() -> None:
    trace = new_trace_id()
    assert valid_trace_id(trace) == trace
    header = traceparent(trace)
    assert trace_id_from(header) == trace
    assert valid_trace_id("x" * 32) is None
    assert valid_trace_id(123) is None


def test_task_headers_carry_only_the_bound_trace_id() -> None:
    import structlog

    structlog.contextvars.clear_contextvars()
    assert task_headers() == {}
    trace = new_trace_id()
    structlog.contextvars.bind_contextvars(trace_id=trace, request_id="r", tenant_id="t")
    try:
        assert current_trace_id() == trace
        assert task_headers() == {"nexus_trace_id": trace}
    finally:
        structlog.contextvars.clear_contextvars()


# ================================================================== /metrics protection


async def _scrape(*, deployed: bool, token: str | None, header: str | None = None) -> int:
    from types import SimpleNamespace

    from pydantic import SecretStr

    from nexus.api.metrics import metrics

    settings = SimpleNamespace(
        is_deployed=deployed, metrics_token=SecretStr(token) if token else None
    )
    request: Any = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(container=SimpleNamespace(settings=settings))),
        headers={"authorization": header} if header else {},
    )
    return (await metrics(request)).status_code


async def test_metrics_are_closed_when_deployed_without_a_token() -> None:
    assert await _scrape(deployed=True, token=None) == 404
    assert await _scrape(deployed=False, token=None) == 200  # local development
    assert await _scrape(deployed=True, token="t" * 24) == 401
    assert await _scrape(deployed=True, token="t" * 24, header="Bearer " + "t" * 24) == 200
    assert await _scrape(deployed=False, token="t" * 24, header="Bearer wrong") == 401
