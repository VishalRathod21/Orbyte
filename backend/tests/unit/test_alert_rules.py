"""Alert rules and scrape configuration (deploy/observability/; Milestone 2, workstream C).

Prometheus itself is not part of the repository (pulling it, and so ``promtool check rules``,
needs the operator's approval), so this is a structural check: the files parse, every rule is
complete, names are unique, severities follow the file's scheme, brackets balance, and every
metric an expression reads is either a documented Nexus metric (docs/observability.md) or one of
the redis_exporter metrics below, checked against the exporter's source. The Redis thresholds are
pinned to the agreed values.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs here

ROOT = Path(__file__).resolve().parents[3]
ALERTS = ROOT / "deploy" / "observability" / "nexus-alerts.yml"
PROMETHEUS = ROOT / "deploy" / "observability" / "prometheus.yml"
OBSERVABILITY_DOC = ROOT / "docs" / "observability.md"

# oliver006/redis_exporter, namespace "redis" (its default). Checked in its source
# (exporter/exporter.go metric maps, exporter/info.go errorstats) on 2026-11-29:
#   evicted_keys -> evicted_keys_total (counter); used_memory -> memory_used_bytes;
#   maxmemory -> memory_max_bytes; uptime_in_seconds -> uptime_in_seconds;
#   errorstat_<TYPE> -> errors_total{err="<TYPE>"}; up (no labels).
REDIS_EXPORTER_METRICS = frozenset({
    "redis_evicted_keys_total", "redis_memory_used_bytes", "redis_memory_max_bytes",
    "redis_uptime_in_seconds", "redis_errors_total", "redis_up",
})  # fmt: skip
PROMETHEUS_METRICS = frozenset({"up"})
SEVERITIES = frozenset({"page", "warn"})  # page = critical, warn = warning
PROMQL_WORDS = frozenset({
    "sum", "rate", "increase", "max", "min", "avg", "by", "without", "and", "or", "unless",
    "clamp_min", "histogram_quantile", "absent", "le", "on", "ignoring", "group_left",
    "group_right", "bool", "offset", "count", "irate", "delta", "resets", "changes",
})  # fmt: skip
_IDENT = re.compile(r"(?<![\w\"'$.])([a-zA-Z_:][a-zA-Z0-9_:]*)(?![\w\"'(]|\s*\()")


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _rules() -> list[dict[str, Any]]:
    return [rule for group in _load(ALERTS)["groups"] for rule in group["rules"]]


def _documented_nexus_metrics() -> set[str]:
    return set(re.findall(r"^\| `(nexus_[a-z0-9_]+)`", OBSERVABILITY_DOC.read_text("utf-8"), re.M))


def _metrics_in(expr: str) -> set[str]:
    without_labels = re.sub(r"\{[^}]*\}", "", expr)
    without_ranges = re.sub(r"\[[^\]]*\]", "", without_labels)
    without_ranges = re.sub(r"\b(by|without|on|ignoring)\s*\([^)]*\)", "", without_ranges)
    found = set()
    for name in _IDENT.findall(without_ranges):
        if name in PROMQL_WORDS or re.fullmatch(r"\d+[smhd]?", name):
            continue
        found.add(re.sub(r"_(bucket|sum|count)$", "", name) if name.startswith("nexus_") else name)
    return found


def test_the_files_parse_and_prometheus_loads_the_rules() -> None:
    config = _load(PROMETHEUS)
    assert "/etc/prometheus/nexus-alerts.yml" in config["rule_files"]
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    assert set(jobs) == {"nexus-api", "redis"}
    assert jobs["redis"]["static_configs"][0]["targets"] == ["redis-exporter:9121"]


def test_every_rule_is_complete_unique_and_uses_the_severity_scheme() -> None:
    groups = _load(ALERTS)["groups"]
    assert len({g["name"] for g in groups}) == len(groups)
    rules = _rules()
    names = [r["alert"] for r in rules]
    assert len(names) == len(set(names)), "duplicate alert names"
    for rule in rules:
        assert set(rule) <= {"alert", "expr", "for", "labels", "annotations"}, rule["alert"]
        assert rule["expr"].strip(), rule["alert"]
        assert rule["labels"]["severity"] in SEVERITIES, rule["alert"]
        assert rule["annotations"]["summary"].strip(), rule["alert"]
        if "for" in rule:
            assert re.fullmatch(r"\d+[smh]", rule["for"]), rule["alert"]


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: r["alert"])
def test_expressions_balance_and_read_only_known_metrics(rule: dict[str, Any]) -> None:
    expr = rule["expr"]
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    for char in re.sub(r'"[^"]*"', "", expr):
        if char in "([{":
            stack.append(char)
        elif char in pairs:
            assert stack, expr
            assert stack.pop() == pairs[char], expr
    assert not stack, expr
    known = _documented_nexus_metrics() | REDIS_EXPORTER_METRICS | PROMETHEUS_METRICS
    unknown = _metrics_in(expr) - known
    assert not unknown, f"{rule['alert']} reads undocumented metrics: {sorted(unknown)}"


def test_the_redis_alerts_have_the_agreed_thresholds() -> None:
    redis = {r["alert"]: r for r in _rules() if r["alert"].startswith("NexusRedis")}
    flat = {name: " ".join(rule["expr"].split()) for name, rule in redis.items()}
    severity = {name: rule["labels"]["severity"] for name, rule in redis.items()}
    assert flat["NexusRedisKeysEvicted"] == "increase(redis_evicted_keys_total[5m]) > 0"
    assert "/ redis_memory_max_bytes >= 0.70" in flat["NexusRedisMemoryHigh"]
    assert "/ redis_memory_max_bytes >= 0.85" in flat["NexusRedisMemoryCritical"]
    assert flat["NexusRedisWritesRefused"] == 'increase(redis_errors_total{err="OOM"}[5m]) > 0'
    assert flat["NexusRedisDown"] == "redis_up == 0"
    assert "redis_uptime_in_seconds" in flat["NexusRedisRestarted"]
    assert severity == {
        "NexusRedisKeysEvicted": "page", "NexusRedisMemoryHigh": "warn",
        "NexusRedisMemoryCritical": "page", "NexusRedisWritesRefused": "page",
        "NexusRedisDown": "page", "NexusRedisExporterMissing": "page",
        "NexusRedisRestarted": "page",
    }  # fmt: skip
    # an eviction, a refused write or a restart pages at once (no `for:` delay)
    for name in ("NexusRedisKeysEvicted", "NexusRedisWritesRefused", "NexusRedisRestarted"):
        assert "for" not in redis[name], name


def test_no_rule_duplicates_another_rules_expression() -> None:
    exprs = [" ".join(r["expr"].split()) for r in _rules()]
    assert len(exprs) == len(set(exprs))
