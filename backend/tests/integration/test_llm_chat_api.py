"""Task G1: ``POST /v1/llm/chat`` and ``GET /v1/llm/models`` end to end.

Real PostgreSQL (restricted ``nexus_app`` role, forced RLS, migration 0012), Redis and the app.
The provider side is never real: the offline ``fake`` provider, and for the external routes an
``httpx.MockTransport`` standing in for the provider's host. No test here can reach the network
or needs a provider account.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from nexus.modules.gateway import service as gateway_service
from nexus.modules.gateway import usage as usage_module
from nexus.modules.gateway.catalog import ConfigFileError
from nexus.modules.gateway.providers import openai_compatible
from tests.integration.auth_support import Infra, audit_actions
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.gateway_support import app_connection, as_role, set_ctx
from tests.integration.mgmt_support import Org, key_headers, new_org, org_client

PROVIDER_KEY = "gsk-test-provider-key-0123456789abcdef"
PROMPT = "confidential: the merger closes on the ninth of March"
ANSWER = "provider answer mentioning the merger"
OPT_IN = {"external_inference_enabled": True}
MODELS_TOML = """
[[models]]
alias = "echo"
provider = "fake"
model = "echo"
max_output_tokens = 16

[[models]]
alias = "fast"
provider = "groq"
model = "vendor/fast-model"
max_output_tokens = 200
verified_on = 2026-11-25
temperature = true

[[models]]
alias = "general"
provider = "gemini"
model = "vendor/general-model"
max_output_tokens = 200
verified_on = 2026-11-25
"""
Step = Callable[[httpx.Request], Any]


def _completion(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-test-1",
        "choices": [{"message": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 21, "completion_tokens": 7, "total_tokens": 28},
    }
    body.update(overrides)
    return body


class Upstream:
    """The external provider's host, scripted. Records every request that reaches it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.script: list[Step] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        step = self.script.pop(0) if self.script else None
        if step is None:
            return httpx.Response(200, json=_completion())
        result = step(request)
        if asyncio.iscoroutine(result):
            result = await result
        assert isinstance(result, httpx.Response)
        return result


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    up = Upstream()

    def client(*, connect_timeout: float, transport: Any = None) -> httpx.AsyncClient:
        return openai_compatible.new_http_client(
            connect_timeout=connect_timeout, transport=httpx.MockTransport(up.handler)
        )

    monkeypatch.setattr(gateway_service, "new_http_client", client)
    return up


@pytest.fixture
def models_file(tmp_path: Path) -> Path:
    path = tmp_path / "models.toml"
    path.write_text(MODELS_TOML, encoding="utf-8")
    return path


@pytest.fixture
def client(infra: Infra, upstream: Upstream, models_file: Path) -> Iterator[TestClient]:
    with org_client(
        infra, raise_server_exceptions=False, llm_models_file=models_file,
        llm_groq_api_key=PROVIDER_KEY,
    ) as c:  # fmt: skip
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "developer", "member", "viewer"))


@pytest.fixture
def other(client: TestClient) -> Org:
    """A second, unrelated workspace on the same deployment."""
    return new_org(client, with_roles=("owner",))


@contextmanager
def pg_error(state: str, match: str | None = None) -> Iterator[None]:
    with pytest.raises(asyncpg.PostgresError, match=match) as info:
        yield
    assert info.value.sqlstate == state, info.value


def chat(org: Org, who: str | dict[str, str], model: str = "echo", **body: Any) -> httpx.Response:
    payload = {"model": model, "messages": [{"role": "user", "content": PROMPT}], **body}
    return org.post("/v1/llm/chat", who, json=payload)


async def usage_rows(pg: PostgresInfo, tenant: uuid.UUID) -> list[dict[str, Any]]:
    """Read as the runtime role inside the tenant's context: exactly what the app can see."""
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, tenant)
        rows = await conn.fetch("SELECT * FROM llm_usage_events ORDER BY created_at, attempt_no")
    return [dict(r) for r in rows]


def opt_in(org: Org, value: Any = True) -> None:
    resp = org.patch(
        "/v1/tenant", "owner", json={"settings": {"external_inference_enabled": value}}
    )
    assert resp.status_code == 200, resp.text


# ================================================================== the offline path


async def test_session_chat_returns_the_contract_and_records_usage(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    resp = org.client.post(
        "/v1/llm/chat",
        headers={**org["developer"].headers, "X-Request-ID": "req-g1-session"},
        json={"model": "echo", "messages": [{"role": "user", "content": "one two three"}]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-request-id"] == "req-g1-session"
    body = resp.json()
    assert body == {
        "id": body["id"],
        "request_id": "req-g1-session",
        "model": "echo",
        "fallback_from": None,  # Phase 2: set only when a configured fallback answered
        "provider": "fake",
        "provider_model": "echo",
        "output": {"role": "assistant", "content": "FAKE: one two three"},
        "finish_reason": "stop",
        "usage": {"input_tokens": 3, "output_tokens": 3, "total_tokens": 6,
                  "source": "provider_reported"},
        "latency_ms": body["latency_ms"],
    }  # fmt: skip
    assert upstream.requests == []  # the offline provider never touches the provider host

    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert str(row["id"]) == body["id"]
    assert row["tenant_id"] == org.tenant_id
    assert (row["actor_type"], row["user_id"], row["api_key_id"]) == (
        "user", org["developer"].user_id, None,
    )  # fmt: skip
    assert (row["model_alias"], row["provider"], row["provider_model"], row["external"]) == (
        "echo", "fake", "echo", False,
    )  # fmt: skip
    assert (row["status"], row["error_class"], row["usage_source"]) == (
        "succeeded", None, "provider_reported",
    )  # fmt: skip
    assert (row["input_tokens"], row["output_tokens"], row["attempt_no"]) == (3, 3, 1)
    assert row["request_id"] == "req-g1-session"
    assert row["created_at"] is not None


async def test_api_key_chat_and_roles(org: Org, migrated_postgres: PostgresInfo) -> None:
    key = org.api_key("developer")
    resp = chat(org, key_headers(key["secret"]))
    assert resp.status_code == 200, resp.text
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["actor_type"], r["user_id"], str(r["api_key_id"])) for r in rows] == [
        ("api_key", None, key["api_key"]["id"]),
    ]  # fmt: skip
    for role in ("owner", "developer", "member"):
        assert chat(org, role).status_code == 200, role


async def test_authentication_and_permission_are_required(
    org: Org, owner_conn: asyncpg.Connection, migrated_postgres: PostgresInfo
) -> None:
    body = {"model": "echo", "messages": [{"role": "user", "content": "x"}]}
    assert org.client.post("/v1/llm/chat", json=body).status_code == 401
    assert org.client.get("/v1/llm/models").status_code == 401
    assert org.client.post("/v1/llm/chat", json=body, headers=key_headers("nx_live_bad_key"))\
        .status_code == 401  # fmt: skip

    # viewer holds no gateway:use, as a session and as an API key.
    viewer_key = org.api_key("viewer")["secret"]
    for who in ("viewer", key_headers(viewer_key)):
        assert chat(org, who).status_code == 403
        assert org.get("/v1/llm/models", who).status_code == 403
    denied = [
        json.loads(r["details"])
        for r in await audit_actions(owner_conn, org.tenant_id)
        if r["action"] == "authz.denied"
    ]
    assert len(denied) == 4
    assert {d["permission"] for d in denied} == {"gateway:use"}
    assert await usage_rows(migrated_postgres, org.tenant_id) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"model": "echo"},
        {"model": "echo", "messages": []},
        {"model": "Echo", "messages": [{"role": "user", "content": "x"}]},
        {"model": "echo", "messages": [{"role": "tool", "content": "x"}]},
        {"model": "echo", "messages": [{"role": "user", "content": ""}]},
        {"model": "echo", "messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
        {"model": "echo", "messages": [{"role": "user", "content": "x", "name": "bob"}]},
        {"model": "echo", "messages": [{"role": "assistant", "content": "x"}]},
        {"model": "echo", "messages": [{"role": "user", "content": "x"},
                                       {"role": "system", "content": "late"},
                                       {"role": "user", "content": "y"}]},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "stream": True},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "n": 2},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "tools": []},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "provider": "groq"},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "max_output_tokens": 0},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "temperature": 2.5},
        {"model": "echo", "messages": [{"role": "user", "content": "x"}], "max_tokens": 5},
    ],
)  # fmt: skip
def test_request_validation_is_strict(org: Org, payload: dict[str, Any]) -> None:
    resp = org.post("/v1/llm/chat", "developer", json=payload)
    assert resp.status_code == 422, resp.text
    assert resp.headers["content-type"].startswith("application/problem+json")


def test_unknown_alias_temperature_and_conversation(org: Org) -> None:
    resp = chat(org, "developer", "no-such-model")
    assert (resp.status_code, resp.json()["code"]) == (404, "model_not_found")
    # A provider's own model id is not an alias: clients can never pick the provider model.
    assert chat(org, "developer", "vendor-fast-model").status_code == 404
    resp = chat(org, "developer", "echo", temperature=0.1)
    assert (resp.status_code, resp.json()["code"]) == (422, "temperature_not_supported")

    turns = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "a b c d e f g h i j k l m n o p q r s t"},
    ]
    resp = org.post(
        "/v1/llm/chat",
        "developer",
        json={"model": "echo", "messages": turns, "max_output_tokens": 4},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"]["content"] == "FAKE: a b c d"
    assert body["finish_reason"] == "length"
    assert body["usage"]["output_tokens"] == 4


def test_models_listing(org: Org) -> None:
    resp = org.get("/v1/llm/models", "member")
    assert resp.status_code == 200, resp.text
    items = {m["model"]: m for m in resp.json()["items"]}
    assert items["echo"] == {
        "model": "echo", "provider": "fake", "provider_model": "echo", "external": False,
        "max_output_tokens": 16, "temperature": False, "tier": "standard", "available": True,
        # Phase 2: declared metadata (none declared here; a local route's prices default to 0).
        "context_window": None, "input_price_microusd_per_mtok": 0,
        "output_price_microusd_per_mtok": 0, "fallback": None,
    }  # fmt: skip
    # External routes: not available until the workspace opts in (and gemini has no key at all).
    assert (items["fast"]["external"], items["fast"]["available"]) == (True, False)
    assert (items["general"]["external"], items["general"]["available"]) == (True, False)
    opt_in(org)
    items = {m["model"]: m for m in org.get("/v1/llm/models", "member").json()["items"]}
    assert (items["fast"]["available"], items["general"]["available"]) == (True, False)


# ================================================================== privacy


async def test_local_only_is_the_default_and_makes_no_network_call(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    key = org.api_key("developer")["secret"]
    for who in ("owner", "developer", "member", key_headers(key)):
        for alias in ("fast", "general"):
            resp = chat(org, who, alias)
            assert resp.status_code == 403, (who, alias, resp.text)
            assert resp.json()["code"] == "external_inference_not_enabled"
    assert upstream.requests == []  # nothing left the process
    assert await usage_rows(migrated_postgres, org.tenant_id) == []


async def test_only_owner_or_admin_sessions_can_opt_in(
    org: Org, upstream: Upstream, owner_conn: asyncpg.Connection
) -> None:
    key = org.api_key("developer")["secret"]
    body = {"settings": OPT_IN}
    # Ordinary members, read-only roles and every API key are refused by the existing M1 path.
    for who in ("developer", "member", "viewer", key_headers(key)):
        assert org.patch("/v1/tenant", who, json=body).status_code == 403, who
    assert chat(org, "developer", "fast").status_code == 403
    # No request field can stand in for the workspace setting.
    for extra in ({"external_inference_enabled": True}, {"settings": OPT_IN}):
        assert chat(org, "developer", "fast", **extra).status_code == 422
    assert upstream.requests == []

    opt_in(org)
    resp = chat(org, "developer", "fast")
    assert resp.status_code == 200, resp.text
    # An API key may use the opted-in workspace's external route; it could not have enabled it.
    assert chat(org, key_headers(key), "fast").status_code == 200
    assert len(upstream.requests) == 2
    # The change is in the audit trail (key name only, by the existing M1 rule).
    updated = [
        json.loads(r["details"])
        for r in await audit_actions(owner_conn, org.tenant_id)
        if r["action"] == "tenant.updated"
    ]
    assert updated[-1]["settings_keys"] == ["external_inference_enabled"]


@pytest.mark.parametrize("value", [False, "true", 1, "yes", None, {"on": True}, [True]])
def test_only_the_exact_value_true_opts_in(org: Org, upstream: Upstream, value: Any) -> None:
    opt_in(org, value)
    assert chat(org, "owner", "fast").status_code == 403
    assert upstream.requests == []


async def test_opt_in_is_per_workspace_and_revocable(
    org: Org, other: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    assert chat(org, "owner", "fast").status_code == 200
    # Another workspace on the same deployment is still local-only.
    assert chat(other, "owner", "fast").status_code == 403
    assert len(upstream.requests) == 1
    # Switching it off takes effect on the next request.
    assert org.patch("/v1/tenant", "owner", json={"settings": {}}).status_code == 200
    assert chat(org, "owner", "fast").status_code == 403
    assert len(upstream.requests) == 1
    assert len(await usage_rows(migrated_postgres, org.tenant_id)) == 1
    assert await usage_rows(migrated_postgres, other.tenant_id) == []


# ================================================================== the external path


async def test_external_request_shape_response_and_usage(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    resp = chat(org, "developer", "fast", max_output_tokens=50, temperature=0.2)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["provider"], body["provider_model"], body["model"]) == (
        "groq", "vendor/fast-model", "fast",
    )  # fmt: skip
    assert body["output"] == {"role": "assistant", "content": ANSWER}
    assert body["usage"] == {
        "input_tokens": 21, "output_tokens": 7, "total_tokens": 28, "source": "provider_reported",
    }  # fmt: skip

    (sent,) = upstream.requests
    assert str(sent.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {PROVIDER_KEY}"
    assert json.loads(sent.content) == {
        "model": "vendor/fast-model",
        "messages": [{"role": "user", "content": PROMPT}],
        "max_completion_tokens": 50,
        "temperature": 0.2,
    }

    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert (row["provider"], row["provider_model"], row["external"], row["status"]) == (
        "groq", "vendor/fast-model", True, "succeeded",
    )  # fmt: skip
    assert (row["input_tokens"], row["output_tokens"], row["http_status"]) == (21, 7, 200)
    assert (row["max_output_tokens"], row["provider_request_id"]) == (50, "chatcmpl-test-1")
    # Usage records hold metadata only: no prompt, no answer, no key, in any column.
    flat = json.dumps(row, default=str)
    assert PROMPT not in flat
    assert ANSWER not in flat
    assert PROVIDER_KEY not in flat
    assert "merger" not in flat


def test_a_route_without_a_provider_key_is_503(org: Org, upstream: Upstream) -> None:
    opt_in(org)
    resp = chat(org, "owner", "general")  # gemini: no NEXUS_LLM_GEMINI_API_KEY in this app
    assert (resp.status_code, resp.json()["code"]) == (503, "provider_not_configured")
    assert upstream.requests == []


async def test_missing_usage_is_reported_as_unavailable(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    upstream.script = [lambda _: httpx.Response(200, json=_completion(usage=None))]
    resp = chat(org, "owner", "fast")
    assert resp.status_code == 200
    assert resp.json()["usage"] == {
        "input_tokens": None, "output_tokens": None, "total_tokens": None, "source": "unavailable",
    }  # fmt: skip
    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert (row["usage_source"], row["input_tokens"], row["output_tokens"]) == (
        "unavailable", None, None,
    )  # fmt: skip


# ================================================================== failures, retries, deadline


@pytest.mark.parametrize(
    ("step", "status", "code", "error_class", "http_status"),
    [
        (lambda _: httpx.Response(500, json={"error": {"message": PROMPT}}), 502,
         "provider_error", "provider_unavailable", 500),
        (lambda _: httpx.Response(503, text="overloaded"), 502, "provider_error",
         "provider_unavailable", 503),
        (lambda _: httpx.Response(400, json={"error": {"message": PROMPT}}), 502,
         "provider_error", "provider_rejected", 400),
        (lambda _: httpx.Response(401, json={"error": {"message": PROVIDER_KEY}}), 502,
         "provider_error", "provider_auth_failed", 401),
        (lambda _: httpx.Response(200, text="<html>not json</html>"), 502, "provider_error",
         "malformed_response", 200),
        (lambda _: httpx.Response(200, json={"choices": []}), 502, "provider_error",
         "malformed_response", 200),
        (lambda _: httpx.Response(302, headers={"location": "https://elsewhere.test/"}), 502,
         "provider_error", "provider_unavailable", 302),
    ],
)  # fmt: skip
async def test_provider_failures_are_not_retried_and_are_recorded(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo,
    step: Step, status: int, code: str, error_class: str, http_status: int,
) -> None:  # fmt: skip
    opt_in(org)
    upstream.script = [step]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (status, code)
    assert len(upstream.requests) == 1  # one call: no retry, no redirect followed, no fallback
    # Nothing from the provider's answer reaches the client.
    assert PROMPT not in resp.text
    assert PROVIDER_KEY not in resp.text
    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert (row["status"], row["error_class"], row["http_status"], row["attempt_no"]) == (
        "failed", error_class, http_status, 1,
    )  # fmt: skip
    assert (row["usage_source"], row["input_tokens"]) == ("unavailable", None)


async def test_429_is_never_retried_and_keeps_retry_after(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    upstream.script = [lambda _: httpx.Response(429, json={}, headers={"retry-after": "17"})]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (429, "provider_rate_limited")
    assert resp.headers["retry-after"] == "17"
    upstream.script = [lambda _: httpx.Response(429, json={})]
    resp = chat(org, "owner", "fast")
    assert resp.status_code == 429
    assert "retry-after" not in resp.headers
    assert len(upstream.requests) == 2  # one per client request
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["error_class"], r["http_status"]) for r in rows] == [
        ("provider_rate_limited", 429), ("provider_rate_limited", 429),
    ]  # fmt: skip


async def test_one_retry_only_when_no_connection_was_made(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)
    upstream.script = [_refuse_connection]
    resp = chat(org, "owner", "fast")
    assert resp.status_code == 200, resp.text
    assert len(upstream.requests) == 2
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["attempt_no"], r["status"], r["error_class"], r["http_status"]) for r in rows] == [
        (1, "not_sent", "not_sent", None), (2, "succeeded", None, 200),
    ]  # fmt: skip
    assert rows[0]["request_id"] == rows[1]["request_id"]

    upstream.requests.clear()
    upstream.script = [_refuse_connection, _refuse_connection]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (502, "provider_unreachable")
    assert len(upstream.requests) == 2  # never a third attempt


async def test_ambiguous_failures_are_not_retried(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo
) -> None:
    opt_in(org)

    def read_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    def dropped(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("peer closed connection", request=request)

    upstream.script = [read_timeout]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (504, "provider_timeout")
    upstream.script = [dropped]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (502, "provider_error")
    assert len(upstream.requests) == 2  # one call each: the inference may already have run
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["status"], r["error_class"]) for r in rows] == [
        ("failed", "provider_timeout"), ("failed", "transport_error"),
    ]  # fmt: skip


async def test_total_deadline(
    infra: Infra, upstream: Upstream, models_file: Path, migrated_postgres: PostgresInfo
) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200, json=_completion())

    with org_client(
        infra, raise_server_exceptions=False, llm_models_file=models_file,
        llm_groq_api_key=PROVIDER_KEY, llm_request_timeout_seconds=0.3,
    ) as c:  # fmt: skip
        org = new_org(c, with_roles=("owner",))
        opt_in(org)
        upstream.script = [slow]
        loop = asyncio.get_running_loop()
        started = loop.time()
        resp = await loop.run_in_executor(None, lambda: chat(org, "owner", "fast"))
        elapsed = loop.time() - started
    assert (resp.status_code, resp.json()["code"]) == (504, "provider_timeout")
    assert elapsed < 5
    assert len(upstream.requests) == 1
    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert (row["status"], row["error_class"]) == ("failed", "provider_timeout")
    assert 250 <= row["latency_ms"] <= 5000


# ================================================================== tenant isolation


async def test_usage_rows_are_isolated_per_tenant(
    org: Org, other: Org, migrated_postgres: PostgresInfo
) -> None:
    pg = migrated_postgres
    assert chat(org, "developer").status_code == 200
    assert chat(other, "owner").status_code == 200
    mine, theirs = await usage_rows(pg, org.tenant_id), await usage_rows(pg, other.tenant_id)
    assert {r["tenant_id"] for r in mine} == {org.tenant_id}
    assert len(mine) == 1
    assert {r["tenant_id"] for r in theirs} == {other.tenant_id}
    assert len(theirs) == 1

    insert = (
        "INSERT INTO llm_usage_events (id, tenant_id, request_id, attempt_no, actor_type, "
        "user_id, model_alias, provider, provider_model, external, status, usage_source, "
        "max_output_tokens, latency_ms) VALUES ($1, $2, 'r', 1, 'user', $3, 'echo', 'fake', "
        "'echo', false, 'succeeded', 'unavailable', 1, 1)"
    )
    me, them = org["developer"].user_id, other["owner"].user_id
    async with app_connection(pg) as conn:
        async with conn.transaction():
            await set_ctx(conn, org.tenant_id, me)
            # Even an explicit filter for the other tenant finds nothing.
            assert await conn.fetchval(
                "SELECT count(*) FROM llm_usage_events WHERE tenant_id = $1", other.tenant_id
            ) == 0  # fmt: skip
            assert await conn.fetchval("SELECT count(*) FROM llm_usage_events") == 1
        # No context at all: nothing is visible and nothing can be written.
        async with conn.transaction():
            assert await conn.fetchval("SELECT count(*) FROM llm_usage_events") == 0
        # A forged tenant, a forged tenant and user, and another person's user id.
        for tenant, user in ((other.tenant_id, me), (other.tenant_id, them), (org.tenant_id, them)):
            with pg_error("42501", "row-level security"):
                async with conn.transaction():
                    await set_ctx(conn, org.tenant_id, me)
                    await conn.execute(insert, uuid.uuid4(), tenant, user)
        with pg_error("42501", "row-level security"):
            async with conn.transaction():  # no context
                await conn.execute(insert, uuid.uuid4(), org.tenant_id, me)
        # The same statement for the caller's own tenant and user is accepted, so the refusals
        # above come from the policy and not from the statement.
        tx = conn.transaction()
        await tx.start()
        await set_ctx(conn, org.tenant_id, me)
        await conn.execute(insert, uuid.uuid4(), org.tenant_id, me)
        await tx.rollback()
        # Append-only: no UPDATE, DELETE or TRUNCATE for the runtime role.
        for statement in (
            "UPDATE llm_usage_events SET input_tokens = 0",
            "DELETE FROM llm_usage_events",
            "TRUNCATE llm_usage_events",
        ):
            with pg_error("42501", "permission denied"):
                async with conn.transaction():
                    await set_ctx(conn, org.tenant_id, me)
                    await conn.execute(statement)


async def test_other_roles_have_no_access_and_rows_are_immutable(
    org: Org, migrated_postgres: PostgresInfo, owner_conn: asyncpg.Connection
) -> None:
    pg = migrated_postgres
    assert chat(org, "developer").status_code == 200
    for role in ("nexus_recon", "nexus_ledger"):
        async with as_role(pg, role) as conn:
            with pg_error("42501", "permission denied"):
                await conn.fetchval("SELECT count(*) FROM llm_usage_events")
    # The migration role owns the table, but forced RLS gives it no policy: it sees no rows, and
    # the append-only trigger refuses changes even from the owner.
    async with owner_conn.transaction():
        await owner_conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(org.tenant_id))
        assert await owner_conn.fetchval("SELECT count(*) FROM llm_usage_events") == 0
    with pg_error("42501", "append-only"):
        await owner_conn.execute("TRUNCATE llm_usage_events")
    assert await owner_conn.execute("DELETE FROM llm_usage_events") == "DELETE 0"
    assert len(await usage_rows(pg, org.tenant_id)) == 1


# ================================================================== secret hygiene and startup


async def test_key_prompt_and_answer_never_reach_logs_errors_or_tables(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo,
    owner_conn: asyncpg.Connection, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    bodies: list[str] = []
    with caplog.at_level("DEBUG"):
        opt_in(org)
        upstream.script = [
            lambda _: httpx.Response(200, json=_completion()),
            lambda _: httpx.Response(401, json={"error": {"message": f"key {PROVIDER_KEY}"}}),
            lambda _: httpx.Response(500, text=f"echo: {PROMPT}"),
            lambda _: httpx.Response(429, json={"error": {"message": PROMPT}}),
            _refuse_connection,
            _refuse_connection,
        ]
        for _ in range(5):
            resp = chat(org, "developer", "fast")
            if resp.status_code != 200:
                bodies.append(resp.text)
        bodies.append(org.get("/v1/llm/models", "developer").text)
        bodies.append(chat(org, "viewer", "fast").text)
    captured = capsys.readouterr()
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    audit = await audit_actions(owner_conn, org.tenant_id)
    haystacks = {
        "stdout": captured.out,
        "stderr": captured.err,
        "log_records": "\n".join(
            r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in caplog.records
        ),
        "error_bodies": "\n".join(bodies),
        "usage_rows": json.dumps(rows, default=str),
        "audit": "\n".join(str(dict(r)) for r in audit),
    }
    assert len(rows) == 6
    assert len(bodies) == 6
    assert any("llm_attempt" in text for text in haystacks.values())  # the logs were captured
    leaks = [
        (name, where)
        for name, secret in (("key", PROVIDER_KEY), ("prompt", PROMPT), ("answer", ANSWER))
        for where, text in haystacks.items()
        if secret in text
    ]
    assert leaks == []


def test_a_bad_routes_file_stops_startup(infra: Infra, tmp_path: Path) -> None:
    bad = tmp_path / "models.toml"
    bad.write_text(
        '[[models]]\nalias = "fast"\nprovider = "groq"\nmodel = "placeholder-id"\n'
        "max_output_tokens = 10\nverified_on = 2026-11-25\n",
        encoding="utf-8",
    )
    with (
        pytest.raises(ConfigFileError, match="replace the placeholder"),
        org_client(infra, llm_models_file=bad),
    ):
        pass


def test_without_a_routes_file_every_alias_is_unknown(infra: Infra) -> None:
    with org_client(infra, raise_server_exceptions=False) as c:
        org = new_org(c, with_roles=("owner",))
        assert org.get("/v1/llm/models", "owner").json() == {"items": []}
        assert chat(org, "owner").status_code == 404


# ================================================================== G1.3 failure-path regressions


@pytest.mark.parametrize(
    "body",
    [b"[" * 200_000, b'{"choices":' + b"[" * 200_000],
    ids=["arrays", "inside-choices"],
)
async def test_deeply_nested_json_is_a_502_and_a_failed_row(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo, body: bytes
) -> None:
    opt_in(org)
    upstream.script = [lambda _: httpx.Response(200, content=body)]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (502, "provider_error")
    assert resp.json()["detail"] == "The model provider could not complete the request"
    assert "[[" not in resp.text
    assert "Traceback" not in resp.text
    assert "RecursionError" not in resp.text
    assert len(upstream.requests) == 1
    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert (row["status"], row["error_class"], row["http_status"]) == (
        "failed", "malformed_response", 200,
    )  # fmt: skip


@pytest.mark.parametrize("status", [600, 999])
async def test_invalid_upstream_status_is_a_502_with_a_null_status_row(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo, status: int
) -> None:
    opt_in(org)
    upstream.script = [
        lambda _: httpx.Response(status, json={"error": {"message": PROMPT}}),
    ]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (502, "provider_error")
    assert str(status) not in resp.text
    assert PROMPT not in resp.text
    assert len(upstream.requests) == 1  # never retried
    # The real table accepted the row: the out-of-range number never reached the column.
    (row,) = await usage_rows(migrated_postgres, org.tenant_id)
    assert (row["status"], row["error_class"], row["http_status"], row["usage_source"]) == (
        "failed", "invalid_status", None, "unavailable",
    )  # fmt: skip


@pytest.mark.parametrize("seconds", ["3600", "3601", "86400"])
def test_long_retry_after_is_passed_through_unshortened(
    org: Org, upstream: Upstream, seconds: str
) -> None:
    opt_in(org)
    upstream.script = [lambda _: httpx.Response(429, json={}, headers={"retry-after": seconds})]
    resp = chat(org, "owner", "fast")
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == seconds
    assert len(upstream.requests) == 1


def test_http_date_retry_after_is_relayed_as_seconds(org: Org, upstream: Upstream) -> None:
    opt_in(org)
    when = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
    header = format_datetime(when, usegmt=True)
    upstream.script = [lambda _: httpx.Response(429, json={}, headers={"retry-after": header})]
    resp = chat(org, "owner", "fast")
    assert resp.status_code == 429
    assert 7190 <= int(resp.headers["retry-after"]) <= 7200


@pytest.mark.parametrize(
    "header",
    ["2m59.56s", "soon", "-5", "1e3", "999999999", "Tue, 24 Nov 2026 12:02:00 +0000",
     "2026-11-24T12:02:00Z"],
)  # fmt: skip
def test_non_standard_retry_after_is_not_relayed(org: Org, upstream: Upstream, header: str) -> None:
    opt_in(org)
    upstream.script = [lambda _: httpx.Response(429, json={}, headers={"retry-after": header})]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (429, "provider_rate_limited")
    assert "retry-after" not in resp.headers


def _all_log_text(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> str:
    """Everything the process logged, whichever way the test runner captured it."""
    captured = capsys.readouterr()
    records = "\n".join(
        r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in caplog.records
    )
    return captured.out + captured.err + records


class _BrokenUsageWrites:
    """Makes the gateway's usage insert fail on demand, like a database outage mid-request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fail_attempts: set[int] | None = None  # None = every write fails
        self.failures = 0
        self._real = usage_module.record
        monkeypatch.setattr(usage_module, "record", self._record)

    async def _record(self, session: Any, event: Any) -> Any:
        if self.fail_attempts is None or event.attempt_no in self.fail_attempts:
            self.failures += 1
            raise RuntimeError(f"usage write failed for a request about: {PROMPT}")
        return await self._real(session, event)


async def test_usage_write_failure_does_not_mask_a_429(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    opt_in(org)
    broken = _BrokenUsageWrites(monkeypatch)
    upstream.script = [lambda _: httpx.Response(429, json={}, headers={"retry-after": "86400"})]
    with caplog.at_level("DEBUG"):
        resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (429, "provider_rate_limited")
    assert resp.headers["retry-after"] == "86400"
    assert len(upstream.requests) == 1
    assert broken.failures == 1
    assert await usage_rows(migrated_postgres, org.tenant_id) == []
    out = _all_log_text(capsys, caplog)
    assert "llm_usage_record_failed" in out
    assert PROMPT not in out


async def test_usage_write_failure_does_not_cancel_the_connection_retry(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    opt_in(org)
    broken = _BrokenUsageWrites(monkeypatch)
    broken.fail_attempts = {1}
    upstream.script = [_refuse_connection]
    resp = chat(org, "owner", "fast")
    assert resp.status_code == 200, resp.text
    assert resp.json()["output"]["content"] == ANSWER
    assert len(upstream.requests) == 2  # the retry still happened, and only once
    assert broken.failures == 1
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["attempt_no"], r["status"]) for r in rows] == [(2, "succeeded")]


@pytest.mark.parametrize(
    ("step", "status", "code"),
    [
        (lambda _: httpx.Response(500, json={}), 502, "provider_error"),
        (lambda _: httpx.Response(200, text="not json"), 502, "provider_error"),
        (lambda _: httpx.Response(600, json={}), 502, "provider_error"),
    ],
)
def test_usage_write_failure_adds_no_retry_for_answered_failures(
    org: Org, upstream: Upstream, monkeypatch: pytest.MonkeyPatch,
    step: Step, status: int, code: str,
) -> None:  # fmt: skip
    opt_in(org)
    _BrokenUsageWrites(monkeypatch)
    upstream.script = [step]
    resp = chat(org, "owner", "fast")
    assert (resp.status_code, resp.json()["code"]) == (status, code)
    assert len(upstream.requests) == 1


async def test_usage_write_failure_after_success_is_a_safe_500(
    org: Org, upstream: Upstream, migrated_postgres: PostgresInfo,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    opt_in(org)
    broken = _BrokenUsageWrites(monkeypatch)
    with caplog.at_level("DEBUG"):
        resp = chat(org, "owner", "fast")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "detail": "The request could not be completed",
        "code": "usage_recording_failed",
    }
    # The answer is withheld, and the inference is not repeated.
    assert ANSWER not in resp.text
    assert len(upstream.requests) == 1
    assert broken.failures == 1
    assert await usage_rows(migrated_postgres, org.tenant_id) == []
    out = _all_log_text(capsys, caplog)
    assert "llm_usage_record_failed" in out
    for secret in (ANSWER, PROMPT, PROVIDER_KEY, "Traceback"):
        assert secret not in out

    # The outage ends: the next request works and is recorded.
    broken.fail_attempts = set()
    assert chat(org, "owner", "fast").status_code == 200
    assert len(await usage_rows(migrated_postgres, org.tenant_id)) == 1
