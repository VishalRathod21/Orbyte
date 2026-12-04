"""Process metrics in the Prometheus text format (Phase 4, ADR-0043). No dependency.

A deliberately small registry: counters, gauges and fixed-bucket histograms with labels, exposed
by ``render()`` in the Prometheus text exposition format (version 0.0.4), which Prometheus,
VictoriaMetrics, Grafana Agent and the OpenTelemetry collector all scrape.

Rules for every metric defined with it:

* **No tenant, user, document or request identifiers as labels**, and never content: metrics are
  an operator's view across workspaces, and a label is visible to whoever can scrape. Labels are
  small closed sets (method, route template, status class, provider, model alias, outcome).
* Values are per process. The API usually runs one process per container; with several, each is
  scraped on its own and the scraper aggregates.
* Thread-safe (one lock); recording is a dict update, so it is cheap on hot paths.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

DEFAULT_BUCKETS: Final = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
_MAX_SERIES: Final = 2000  # per metric: a runaway label set is dropped, never unbounded


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(names: Sequence[str], values: Sequence[str], extra: str = "") -> str:
    parts = [f'{n}="{_escape(v)}"' for n, v in zip(names, values, strict=True)]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def _number(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value)) if not float(value).is_integer() else str(int(value))


@dataclass
class _Metric:
    name: str
    help: str
    labelnames: tuple[str, ...]
    kind: str
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _key(self, labels: dict[str, str]) -> tuple[str, ...]:
        if set(labels) != set(self.labelnames):
            raise ValueError(f"{self.name}: labels must be exactly {self.labelnames}")
        return tuple(str(labels[n]) for n in self.labelnames)


@dataclass
class Counter(_Metric):
    _values: dict[tuple[str, ...], float] = field(default_factory=dict, repr=False)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("a counter only goes up")
        key = self._key(labels)
        with self._lock:
            if key not in self._values and len(self._values) >= _MAX_SERIES:
                return
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def samples(self) -> Iterable[str]:
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            yield f"{self.name}{_labels(self.labelnames, key)} {_number(value)}"


@dataclass
class Gauge(_Metric):
    _values: dict[tuple[str, ...], float] = field(default_factory=dict, repr=False)
    # Read at scrape time instead of being set (e.g. a breaker's state).
    collect: Callable[[], dict[tuple[str, ...], float]] | None = field(default=None, repr=False)

    def set(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            if key not in self._values and len(self._values) >= _MAX_SERIES:
                return
            self._values[key] = value

    def add(self, amount: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def samples(self) -> Iterable[str]:
        if self.collect is not None:
            try:
                collected = self.collect()
            except Exception:  # a failing collector must never break the whole scrape
                collected = {}
            with self._lock:
                self._values = dict(collected)
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            yield f"{self.name}{_labels(self.labelnames, key)} {_number(value)}"


@dataclass
class Histogram(_Metric):
    buckets: tuple[float, ...] = DEFAULT_BUCKETS
    _counts: dict[tuple[str, ...], list[int]] = field(default_factory=dict, repr=False)
    _sums: dict[tuple[str, ...], float] = field(default_factory=dict, repr=False)

    def observe(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            counts = self._counts.get(key)
            if counts is None:
                if len(self._counts) >= _MAX_SERIES:
                    return
                counts = self._counts[key] = [0] * (len(self.buckets) + 1)
                self._sums[key] = 0.0
            for index, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[index] += 1
            counts[-1] += 1  # +Inf
            self._sums[key] += value

    def count(self, **labels: str) -> int:
        with self._lock:
            counts = self._counts.get(self._key(labels))
            return counts[-1] if counts else 0

    def samples(self) -> Iterable[str]:
        with self._lock:
            items = sorted((k, list(v), self._sums[k]) for k, v in self._counts.items())
        for key, counts, total in items:
            for bound, count in zip((*self.buckets, math.inf), counts, strict=True):
                le = f'le="{_number(bound)}"'
                yield f"{self.name}_bucket{_labels(self.labelnames, key, le)} {count}"
            yield f"{self.name}_sum{_labels(self.labelnames, key)} {_number(total)}"
            yield f"{self.name}_count{_labels(self.labelnames, key)} {counts[-1]}"


class Registry:
    def __init__(self) -> None:
        self._metrics: dict[str, _Metric] = {}
        self._lock = threading.Lock()

    def _add(self, metric: _Metric) -> _Metric:
        with self._lock:
            existing = self._metrics.get(metric.name)
            if existing is not None:
                if (existing.kind, existing.labelnames) != (metric.kind, metric.labelnames):
                    raise ValueError(f"metric {metric.name} redefined differently")
                return existing
            self._metrics[metric.name] = metric
            return metric

    def counter(self, name: str, help_text: str, labels: Sequence[str] = ()) -> Counter:
        metric = self._add(Counter(name, help_text, tuple(labels), "counter"))
        assert isinstance(metric, Counter)  # noqa: S101 - checked by _add
        return metric

    def gauge(
        self, name: str, help_text: str, labels: Sequence[str] = (),
        collect: Callable[[], dict[tuple[str, ...], float]] | None = None,
    ) -> Gauge:  # fmt: skip
        metric = self._add(Gauge(name, help_text, tuple(labels), "gauge", collect=collect))
        assert isinstance(metric, Gauge)  # noqa: S101 - checked by _add
        if collect is not None:
            metric.collect = collect
        return metric

    def histogram(
        self, name: str, help_text: str, labels: Sequence[str] = (),
        buckets: tuple[float, ...] = DEFAULT_BUCKETS,
    ) -> Histogram:  # fmt: skip
        metric = self._add(Histogram(name, help_text, tuple(labels), "histogram", buckets=buckets))
        assert isinstance(metric, Histogram)  # noqa: S101 - checked by _add
        return metric

    def render(self) -> str:
        with self._lock:
            metrics = sorted(self._metrics.values(), key=lambda m: m.name)
        lines: list[str] = []
        for metric in metrics:
            lines.append(f"# HELP {metric.name} {_escape(metric.help)}")
            lines.append(f"# TYPE {metric.name} {metric.kind}")
            lines.extend(metric.samples())  # type: ignore[attr-defined]
        return "\n".join(lines) + "\n"


# The process registry and the platform's metrics (one definition each).
REGISTRY: Final = Registry()

HTTP_REQUESTS = REGISTRY.counter(
    "nexus_http_requests_total", "HTTP requests by method, route template and status class.",
    ("method", "route", "status"),
)  # fmt: skip
HTTP_DURATION = REGISTRY.histogram(
    "nexus_http_request_duration_seconds", "HTTP request duration by method and route template.",
    ("method", "route"),
)  # fmt: skip
LLM_ATTEMPTS = REGISTRY.counter(
    "nexus_llm_attempts_total",
    "Model provider attempts by provider, model alias, actor type and outcome.",
    ("provider", "model", "actor", "status", "error"),
)
LLM_LATENCY = REGISTRY.histogram(
    "nexus_llm_attempt_duration_seconds", "Model provider attempt duration.",
    ("provider", "model"),
)  # fmt: skip
LLM_TOKENS = REGISTRY.counter(
    "nexus_llm_tokens_total", "Provider-reported tokens by model alias and direction.",
    ("model", "direction"),
)  # fmt: skip
LLM_COST = REGISTRY.counter(
    "nexus_llm_cost_nanousd_total",
    "Known cost in nano-US-dollars (attempts without a declared price are not counted).",
    ("model",),
)
LLM_FALLBACKS = REGISTRY.counter(
    "nexus_llm_fallbacks_total", "Answers given by a configured fallback route.",
    ("from_model", "to_model"),
)  # fmt: skip
RAG_ANSWERS = REGISTRY.counter(
    "nexus_rag_answers_total", "Document questions by answer status and whether it streamed.",
    ("status", "streamed"),
)  # fmt: skip
RAG_PASSAGES = REGISTRY.counter(
    "nexus_rag_passages_total", "Passages shown to the model, by how they were found.",
    ("found_by", "hop"),
)  # fmt: skip
CONVERSATION_STREAMS = REGISTRY.gauge(
    "nexus_conversation_streams_active", "Answer streams currently open in this process."
)
