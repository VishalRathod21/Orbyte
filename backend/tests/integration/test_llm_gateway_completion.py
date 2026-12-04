# ruff: noqa: F811 - pytest fixtures imported from the gateway API test module
"""Phase 2 gateway completion end to end (migration 0021, ADR-0041).

Real PostgreSQL (restricted ``nexus_app``, forced RLS), Redis and the app. External providers are
an ``httpx.MockTransport`` (no network); the local side is the offline fake. Covered: costs in the
ledger, an explicit fallback visible in the response and the ledger, the circuit breaker through
the API, the workspace quota, and the two operational endpoints with their permissions and
workspace isolation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from tests.integration.auth_support import Infra
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import app_connection, set_ctx
from tests.integration.mgmt_support import Org, key_headers, new_org, org_client
from tests.integration.test_llm_chat_api import (  # noqa: F401 - shared fixtures
    PROVIDER_KEY,
    Upstream,
    _completion,
    chat,
    infra,
    opt_in,
    upstream,
    usage_rows,
)

MODELS_TOML = """
[[models]]
alias = "echo"
provider = "fake"
model = "echo"
max_output_tokens = 16
context_window = 4096

[[models]]
alias = "fast"
provider = "groq"
model = "vendor/fast-model"
max_output_tokens = 200
verified_on = 2026-11-25
input_price_microusd_per_mtok = 50000
output_price_microusd_per_mtok = 80000
fallback = "echo"

[[models]]
alias = "general"
provider = "gemini"
model = "vendor/general-model"
max_output_tokens = 200
verified_on = 2026-11-25
"""


def boom(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, json={"error": "overloaded"})


@pytest.fixture
def models_file(tmp_path: Path) -> Path:
    path = tmp_path / "models.toml"
    path.write_text(MODELS_TOML, encoding="utf-8")
    return path


def client_for(infra: Infra, models_file: Path, **settings: Any) -> Any:
    return org_client(
        infra, raise_server_exceptions=False, llm_models_file=models_file,
        llm_groq_api_key=PROVIDER_KEY, llm_gemini_api_key=PROVIDER_KEY, **settings,
    )  # fmt: skip


@pytest.fixture
def client(infra: Infra, upstream: Upstream, models_file: Path) -> Iterator[TestClient]:
    with client_for(infra, models_file, llm_circuit_failure_threshold=3) as c:
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "admin", "developer", "member", "viewer"))


@pytest.fixture
def other(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner",))


# ================================================================== cost and fallback


async def test_a_priced_external_call_records_its_cost(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    resp = chat(org, "member", "fast")
    assert resp.status_code == 200, resp.text
    assert (resp.json()["model"], resp.json()["fallback_from"]) == ("fast", None)
    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    # 21 x 50,000 + 7 x 80,000 = 1,610,000 micro-USD per million tokens = 1,610 nano-USD.
    assert (row["cost_nanousd"], row["fallback_from"]) == (1610, None)
    assert chat(org, "member", "general").status_code == 200  # no declared prices
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert rows[-1]["cost_nanousd"] is None
    assert chat(org, "member", "echo").status_code == 200  # local: zero cost
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert rows[-1]["cost_nanousd"] == 0


async def test_a_failing_external_route_falls_back_visibly(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    upstream.script = [boom]
    resp = chat(org, "member", "fast")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["model"], body["fallback_from"], body["provider"]) == ("echo", "fast", "fake")
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["model_alias"], r["status"], r["fallback_from"]) for r in rows] == [
        ("fast", "failed", None), ("echo", "succeeded", "fast"),
    ]  # fmt: skip


def test_a_rejected_request_does_not_fall_back(org: Org, upstream: Upstream) -> None:
    opt_in(org)
    upstream.script = [lambda r: httpx.Response(400, json={"error": "bad"})]
    resp = chat(org, "member", "fast")
    assert resp.status_code == 502, resp.text
    assert resp.json()["code"] == "provider_error"


async def test_the_breaker_opens_and_the_fallback_keeps_answering(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    upstream.script = [boom, boom, boom]
    for _ in range(3):
        assert chat(org, "member", "fast").json()["fallback_from"] == "fast"
    reached = len(upstream.requests)
    resp = chat(org, "member", "fast")  # breaker open: groq is not called at all
    assert resp.status_code == 200
    assert resp.json()["fallback_from"] == "fast"
    assert len(upstream.requests) == reached
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert rows[-2]["error_class"] == "circuit_open"
    health = org.get("/v1/llm/providers", "developer").json()["items"]
    groq = next(p for p in health if p["provider"] == "groq")
    assert (groq["circuit"], groq["consecutive_failures"]) == ("open", 3)
    assert groq["retry_after_seconds"] >= 1
    # The breaker is per provider: another provider is unaffected.
    general = chat(org, "member", "general")
    assert general.status_code == 200  # gemini is a different provider: unaffected


# ================================================================== workspace quota


def test_the_workspace_quota_refuses_with_429_and_isolates_workspaces(
    infra: Infra, upstream: Upstream, models_file: Path
) -> None:
    with client_for(infra, models_file, llm_requests_per_day_per_workspace=2) as c:
        org = new_org(c, with_roles=("owner", "member"))
        other = new_org(c, with_roles=("owner",))
        assert chat(org, "member").status_code == 200
        assert chat(org, "owner").status_code == 200  # counted per workspace, not per user
        refused = chat(org, "member")
        assert refused.status_code == 429, refused.text
        assert refused.json()["code"] == "workspace_quota_exceeded"
        assert 1 <= int(refused.headers["Retry-After"]) <= 86400
        assert chat(other, "owner").status_code == 200


def test_without_the_setting_there_is_no_quota(org: Org) -> None:
    for _ in range(5):
        assert chat(org, "member").status_code == 200


# ================================================================== operational endpoints


def test_models_show_the_declared_metadata(org: Org) -> None:
    items = {m["model"]: m for m in org.get("/v1/llm/models", "member").json()["items"]}
    assert items["echo"]["context_window"] == 4096
    assert (items["echo"]["input_price_microusd_per_mtok"], items["echo"]["fallback"]) == (0, None)
    fast = items["fast"]
    assert (fast["input_price_microusd_per_mtok"], fast["output_price_microusd_per_mtok"]) == (
        50000, 80000,
    )  # fmt: skip
    assert fast["fallback"] == "echo"
    assert items["general"]["input_price_microusd_per_mtok"] is None  # unknown, not zero


def test_provider_health_never_reveals_keys_or_urls(org: Org) -> None:
    resp = org.get("/v1/llm/providers", "developer")
    assert resp.status_code == 200, resp.text
    items = {p["provider"]: p for p in resp.json()["items"]}
    assert set(items) == {"fake", "groq", "gemini"}
    assert (items["groq"]["configured"], items["gemini"]["configured"]) == (True, True)
    assert items["groq"]["reachable"] is None  # external providers are never probed
    assert items["fake"]["external"] is False
    assert items["groq"]["routes"] == ["fast"]
    assert PROVIDER_KEY not in resp.text
    assert "api.groq.com" not in resp.text


def test_provider_health_permissions(org: Org) -> None:
    for who in ("owner", "admin", "developer"):
        assert org.get("/v1/llm/providers", who).status_code == 200, who
    for who in ("member", "viewer"):
        assert org.get("/v1/llm/providers", who).status_code == 403, who
    developer_key = key_headers(org.api_key("developer", name="ops")["secret"])
    assert org.get("/v1/llm/providers", developer_key).status_code == 200
    member_key = key_headers(org.api_key("member", name="m")["secret"])
    assert org.get("/v1/llm/providers", member_key).status_code == 403


async def test_usage_summary_counts_the_workspaces_own_usage_only(
    org: Org, other: Org, upstream: Upstream
) -> None:
    opt_in(org)
    assert chat(org, "member", "echo").status_code == 200
    assert chat(org, "member", "fast").status_code == 200
    upstream.script = [boom]
    assert chat(org, "member", "fast").json()["fallback_from"] == "fast"
    assert chat(other, "owner", "echo").status_code == 200

    resp = org.get("/v1/llm/usage", "owner", params={"days": 1})
    assert resp.status_code == 200, resp.text
    rows = {(r["model"], r["actor_type"]): r for r in resp.json()["items"]}
    assert set(rows) == {("echo", "user"), ("fast", "user")}
    echo, fast = rows[("echo", "user")], rows[("fast", "user")]
    assert (echo["attempts"], echo["succeeded"], echo["fallback_attempts"]) == (2, 2, 1)
    assert (fast["attempts"], fast["succeeded"], fast["failed"]) == (2, 1, 1)
    assert fast["cost_nanousd"] == 1610
    assert (fast["input_tokens"], fast["output_tokens"]) == (21, 7)
    assert echo["cost_nanousd"] == 0
    # The other workspace sees only its own single request.
    theirs = other.get("/v1/llm/usage", "owner").json()["items"]
    assert [(r["model"], r["attempts"]) for r in theirs] == [("echo", 1)]


def test_usage_summary_permissions_and_bounds(org: Org) -> None:
    for who in ("owner", "admin"):
        assert org.get("/v1/llm/usage", who).status_code == 200, who
    for who in ("developer", "member", "viewer"):
        assert org.get("/v1/llm/usage", who).status_code == 403, who
    admin_key = key_headers(org.api_key("developer", name="k")["secret"])
    assert org.get("/v1/llm/usage", admin_key).status_code == 403  # user sessions only
    assert org.get("/v1/llm/usage", "owner", params={"days": 0}).status_code == 422
    assert org.get("/v1/llm/usage", "owner", params={"days": 93}).status_code == 422


# ================================================================== database (migration 0021)

INSERT = (
    "INSERT INTO llm_usage_events (id, tenant_id, request_id, attempt_no, actor_type, user_id, "
    "api_key_id, model_alias, provider, provider_model, external, status, error_class, "
    "http_status, usage_source, input_tokens, output_tokens, finish_reason, max_output_tokens, "
    "latency_ms, provider_request_id, cost_nanousd, fallback_from) VALUES ($1, "
    "nexus_ctx_tenant(), 'r-1', 1, 'user', $2, NULL, 'echo', 'fake', 'm', false, $3, $4, NULL, "
    "$5, $6, $6, NULL, 8, 5, NULL, $7, $8)"
)


async def test_the_ledger_refuses_a_cost_without_reported_usage(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    owner = org["owner"].user_id

    async def insert(*args: Any) -> str:
        async with app_connection(migrated_postgres) as conn, conn.transaction():
            await set_ctx(conn, org.tenant_id, owner)
            result: str = await conn.execute(INSERT, uuid.uuid4(), owner, *args)
            return result

    ok = ("succeeded", None, "provider_reported", 3, 120, "fast")
    assert await insert(*ok) == "INSERT 0 1"
    for args, match in (
        (("failed", "x", "unavailable", None, 1, None), "ck_llm_usage_events_cost_needs_usage"),
        (("succeeded", None, "provider_reported", 3, -1, None), "ck_llm_usage_events_cost"),
        (("succeeded", None, "provider_reported", 3, 1, "Bad Alias"),
         "ck_llm_usage_events_fallback_from"),
    ):  # fmt: skip
        with pytest.raises(asyncpg.PostgresError, match=match):
            await insert(*args)
