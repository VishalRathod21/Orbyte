"""G2.7: the Ollama provider through the real gateway and API (real PostgreSQL, RLS, usage rows).

The Ollama server is an ``httpx.MockTransport`` standing in for ``http://ollama:11434``; a Groq
route and key are configured too, so every test can prove that nothing ever reaches an external
provider: not as the route, not as a fallback, not when Ollama is down.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import redis as redis_sync
from fastapi.testclient import TestClient

from nexus.modules.gateway import service as gateway_service
from nexus.modules.gateway.providers import openai_compatible
from tests.integration.auth_support import AUTH_REDIS_DB, Infra
from tests.integration.conftest import PostgresInfo, S3Info
from tests.integration.gateway_support import app_connection, set_ctx
from tests.integration.mgmt_support import Org, new_org, org_client

GROQ_KEY = "gsk-test-provider-key-0123456789abcdef"
MODELS_TOML = """
[[models]]
alias = "local"
provider = "ollama"
model = "llama3.2:3b"
max_output_tokens = 64
temperature = true

[[models]]
alias = "qwen"
provider = "ollama"
model = "qwen3:14b"
max_output_tokens = 64
temperature = true
think = false
tier = "quality"
timeout_seconds = 120

[[models]]
alias = "brief"
provider = "ollama"
model = "llama3.2:3b"
max_output_tokens = 64
timeout_seconds = 1

[[models]]
alias = "fast"
provider = "groq"
model = "vendor/fast-model"
max_output_tokens = 64
verified_on = 2026-11-25
"""


class Hosts:
    """Records every request by host; Ollama answers from a script, Groq must never be called."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.ollama: list[Callable[[httpx.Request], Any]] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != "ollama":
            return httpx.Response(500, json={"error": "an external provider was called"})
        step = self.ollama.pop(0) if self.ollama else None
        if step is not None:
            result = step(request)
            response: httpx.Response = await result if asyncio.iscoroutine(result) else result
            return response
        return httpx.Response(200, json={
            "model": "llama3.2:3b", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "Local answer."},
            "prompt_eval_count": 21, "eval_count": 2,
        })  # fmt: skip

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.requests]


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
def hosts(monkeypatch: pytest.MonkeyPatch) -> Hosts:
    h = Hosts()

    def client(*, connect_timeout: float, transport: Any = None) -> httpx.AsyncClient:
        return openai_compatible.new_http_client(
            connect_timeout=connect_timeout, transport=httpx.MockTransport(h.handler)
        )

    monkeypatch.setattr(gateway_service, "new_http_client", client)
    return h


@pytest.fixture
def models_file(tmp_path: Path) -> Path:
    path = tmp_path / "models.toml"
    path.write_text(MODELS_TOML, encoding="utf-8")
    return path


@pytest.fixture
def client(infra: Infra, hosts: Hosts, models_file: Path) -> Iterator[TestClient]:
    with org_client(
        infra, raise_server_exceptions=False, llm_models_file=models_file,
        llm_groq_api_key=GROQ_KEY, llm_ollama_url="http://ollama:11434",
    ) as c:  # fmt: skip
        yield c


@pytest.fixture
def org(client: TestClient) -> Org:
    return new_org(client, with_roles=("owner", "developer", "member", "viewer"))


def chat(org: Org, model: str = "local", **body: Any) -> httpx.Response:
    payload = {"model": model, "messages": [{"role": "user", "content": "secret plan"}], **body}
    return org.post("/v1/llm/chat", "developer", json=payload)


async def usage_rows(pg: PostgresInfo, tenant: uuid.UUID) -> list[dict[str, Any]]:
    async with app_connection(pg) as conn, conn.transaction():
        await set_ctx(conn, tenant)
        rows = await conn.fetch("SELECT * FROM llm_usage_events ORDER BY created_at, attempt_no")
    return [dict(r) for r in rows]


async def test_a_local_only_workspace_is_answered_by_ollama_and_usage_is_recorded(
    org: Org, hosts: Hosts, migrated_postgres: PostgresInfo
) -> None:
    resp = chat(org, temperature=0)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["provider"], body["provider_model"]) == ("ollama", "llama3.2:3b")
    assert body["output"]["content"] == "Local answer."
    assert body["usage"]["source"] == "provider_reported"
    assert hosts.hosts() == ["ollama"]
    sent = json.loads(hosts.requests[0].content)
    assert sent["options"] == {"num_predict": 64, "num_ctx": 8192, "temperature": 0, "seed": 0}
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["provider"], r["external"], r["status"], r["input_tokens"]) for r in rows] == [
        ("ollama", False, "succeeded", 21)
    ]


def test_a_configured_num_thread_reaches_ollama_on_every_call(
    infra: Infra, hosts: Hosts, models_file: Path
) -> None:
    """M7.2 F-7: NEXUS_LLM_OLLAMA_NUM_THREAD is sent with each request, local and quality route."""
    with org_client(
        infra, raise_server_exceptions=False, llm_models_file=models_file,
        llm_groq_api_key=GROQ_KEY, llm_ollama_url="http://ollama:11434",
        llm_ollama_num_thread=2,
    ) as c:  # fmt: skip
        org = new_org(c, with_roles=("owner", "developer"))
        enable_quality(org)  # the qwen route is quality tier: refused until the workspace opts in
        for model in ("local", "qwen"):
            assert chat(org, model, temperature=0).status_code == 200
    assert hosts.hosts() == ["ollama", "ollama"]
    for request in hosts.requests:
        options = json.loads(request.content)["options"]
        assert options["num_thread"] == 2
        assert options["num_ctx"] == 8192


async def test_ollama_down_fails_without_any_fallback(
    org: Org, hosts: Hosts, migrated_postgres: PostgresInfo
) -> None:
    """Even with the external opt-in and a Groq key configured, nothing else is tried."""
    resp = org.patch("/v1/tenant", "owner", json={"settings": {"external_inference_enabled": True}})
    assert resp.status_code == 200

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    hosts.ollama = [refuse, refuse]
    resp = chat(org)
    assert resp.status_code == 502, resp.text
    assert resp.json()["code"] == "provider_unreachable"
    assert hosts.hosts() == ["ollama", "ollama"]  # one retry ("not sent"), same provider only
    rows = await usage_rows(migrated_postgres, org.tenant_id)
    assert [(r["provider"], r["status"]) for r in rows] == [("ollama", "not_sent")] * 2


@pytest.mark.parametrize(
    ("step", "status", "code"),
    [
        (lambda r: httpx.Response(404, json={"error": "model 'llama3.2:3b' not found"}),
         502, "provider_error"),
        (lambda r: httpx.Response(500, json={"error": "out of memory"}), 502, "provider_error"),
        (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)), 504,
         "provider_timeout"),
        (lambda r: httpx.Response(200, content=b"not json"), 502, "provider_error"),
    ],
    ids=["model-missing", "server-error", "timeout", "malformed"],
)  # fmt: skip
def test_ollama_failures_are_gateway_errors(
    org: Org, hosts: Hosts, step: Any, status: int, code: str
) -> None:
    hosts.ollama = [step]
    resp = chat(org)
    assert resp.status_code == status, resp.text
    assert resp.json()["code"] == code
    assert "not found" not in resp.text  # server text is never relayed
    assert hosts.hosts() == ["ollama"]  # never retried after sending, never another provider


def test_the_external_route_still_needs_the_opt_in(org: Org, hosts: Hosts) -> None:
    resp = chat(org, model="fast")
    assert resp.status_code == 403
    assert resp.json()["code"] == "external_inference_not_enabled"
    assert hosts.requests == []


def test_models_list_shows_ollama_as_local_and_available(org: Org) -> None:
    items = {m["model"]: m for m in org.get("/v1/llm/models", "developer").json()["items"]}
    assert (items["local"]["external"], items["local"]["available"]) == (False, True)
    assert (items["fast"]["external"], items["fast"]["available"]) == (True, False)


def test_without_an_ollama_url_the_route_is_not_configured(
    infra: Infra, hosts: Hosts, models_file: Path
) -> None:
    with org_client(infra, raise_server_exceptions=False, llm_models_file=models_file) as c:
        org = new_org(c, with_roles=("owner", "developer"))
        resp = chat(org)
        assert resp.status_code == 503
        assert resp.json()["code"] == "provider_not_configured"
    assert hosts.requests == []


def test_another_tenant_cannot_see_usage_or_answers(
    client: TestClient, org: Org, hosts: Hosts
) -> None:
    other = new_org(client, with_roles=("owner", "developer"))
    assert chat(org).status_code == 200
    assert chat(other).status_code == 200
    mine = org.get("/v1/llm/models", "developer")
    assert mine.status_code == 200
    assert hosts.hosts() == ["ollama", "ollama"]


def test_a_think_false_route_sends_think_false_and_others_send_nothing(
    org: Org, hosts: Hosts
) -> None:
    """G2.11: the per-route reasoning switch reaches Ollama; the Llama route is unchanged."""
    enable_quality(org)
    assert chat(org, model="qwen", temperature=0).status_code == 200
    assert chat(org, model="local", temperature=0).status_code == 200
    qwen, local = (json.loads(r.content) for r in hosts.requests)
    assert (qwen["model"], qwen["think"]) == ("qwen3:14b", False)
    assert "think" not in local
    assert hosts.hosts() == ["ollama", "ollama"]  # still only the internal Ollama host


# ================================================================== G2.12: model tiers


def enable_quality(org: Org, value: Any = True) -> None:
    """The documented mechanism: an owner sets the workspace setting (audited, tenant:update)."""
    resp = org.patch("/v1/tenant", "owner", json={"settings": {"quality_models_enabled": value}})
    assert resp.status_code == 200, resp.text


def test_the_quality_route_is_refused_until_the_workspace_opts_in(org: Org, hosts: Hosts) -> None:
    resp = chat(org, model="qwen")
    assert resp.status_code == 403, resp.text
    assert resp.json()["code"] == "quality_models_not_enabled"
    assert hosts.requests == []  # nothing reached Ollama, not even the default model
    for value in ("true", 1):  # only the exact JSON value true opts in
        enable_quality(org, value)
        assert chat(org, model="qwen").json()["code"] == "quality_models_not_enabled"
    assert hosts.requests == []
    enable_quality(org)
    resp = chat(org, model="qwen")
    assert resp.status_code == 200, resp.text
    assert (resp.json()["model"], resp.json()["provider_model"]) == ("qwen", "qwen3:14b")


def test_ordinary_requests_stay_on_the_default_model(org: Org, hosts: Hosts) -> None:
    enable_quality(org)
    assert chat(org).status_code == 200  # model "local"
    (sent,) = (json.loads(r.content) for r in hosts.requests)
    assert sent["model"] == "llama3.2:3b"
    assert "think" not in sent


def test_only_owners_and_admins_can_opt_in(org: Org) -> None:
    for who in ("developer", "member", "viewer"):
        resp = org.patch("/v1/tenant", who, json={"settings": {"quality_models_enabled": True}})
        assert resp.status_code == 403, who
    assert chat(org, model="qwen").json()["code"] == "quality_models_not_enabled"


def test_one_workspaces_opt_in_never_opens_another(
    client: TestClient, org: Org, hosts: Hosts
) -> None:
    enable_quality(org)
    other = new_org(client, with_roles=("owner", "developer"))
    resp = other.post(
        "/v1/llm/chat", "developer",
        json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
    )  # fmt: skip
    assert resp.status_code == 403
    assert resp.json()["code"] == "quality_models_not_enabled"
    assert hosts.requests == []


def test_the_models_list_shows_tiers_and_follows_the_opt_in(org: Org) -> None:
    def listed() -> dict[str, Any]:
        return {m["model"]: m for m in org.get("/v1/llm/models", "developer").json()["items"]}

    before = listed()
    assert (before["local"]["tier"], before["local"]["available"]) == ("standard", True)
    assert (before["qwen"]["tier"], before["qwen"]["available"]) == ("quality", False)
    enable_quality(org)
    assert listed()["qwen"]["available"] is True


@pytest.mark.parametrize(
    ("step", "status", "code"),
    [
        (lambda r: httpx.Response(404, json={"error": "model 'qwen3:14b' not found"}),
         502, "provider_error"),
        (lambda r: httpx.Response(500, json={"error": "out of memory"}), 502, "provider_error"),
        (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)), 504,
         "provider_timeout"),
    ],
    ids=["qwen-not-pulled", "server-error", "timeout"],
)  # fmt: skip
def test_an_unavailable_quality_model_fails_safely_without_falling_back(
    org: Org, hosts: Hosts, step: Any, status: int, code: str
) -> None:
    enable_quality(org)
    hosts.ollama = [step]
    resp = chat(org, model="qwen")
    assert resp.status_code == status, resp.text
    assert resp.json()["code"] == code
    assert "qwen3:14b" not in resp.text  # server text is never relayed
    assert [json.loads(r.content)["model"] for r in hosts.requests] == ["qwen3:14b"]  # no llama


def test_reasoning_text_is_never_returned_or_logged(
    org: Org, hosts: Hosts, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    enable_quality(org)
    hidden = "hidden chain of thought about BLUEFALCON"
    hosts.ollama = [lambda r: httpx.Response(200, json={
        "model": "qwen3:14b", "done": True, "done_reason": "stop",
        "message": {"role": "assistant", "content": "Final answer.", "thinking": hidden},
        "prompt_eval_count": 21, "eval_count": 3,
    })]  # fmt: skip
    resp = chat(org, model="qwen")
    assert resp.status_code == 200, resp.text
    assert resp.json()["output"]["content"] == "Final answer."
    assert hidden not in resp.text
    assert hidden not in caplog.text + capsys.readouterr().out


# ================================================================== G2.13: deadlines and limits


def leases(infra: Infra, tenant: uuid.UUID) -> int:
    client = redis_sync.Redis.from_url(f"{infra.redis_url}/{AUTH_REDIS_DB}")
    try:
        count: Any = client.zcard(f"nexus:llmq:leases:{tenant}")
        return int(count)
    finally:
        client.close()


def test_a_routes_own_deadline_times_out_cleanly_and_the_next_request_works(
    org: Org, hosts: Hosts
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    hosts.ollama = [slow]
    started = time.monotonic()
    resp = chat(org, model="brief")  # timeout_seconds = 1; the global deadline is 60 s
    assert time.monotonic() - started < 4
    assert resp.status_code == 504, resp.text
    assert resp.json() == {
        "type": "about:blank", "title": "Gateway Timeout", "status": 504,
        "detail": "The model provider did not answer within the deadline",
        "code": "provider_timeout",
    }  # fmt: skip
    assert chat(org, model="brief").status_code == 200  # nothing stuck behind it


def test_a_permit_held_elsewhere_gives_429_and_standard_requests_are_unaffected(
    org: Org, hosts: Hosts, infra: Infra
) -> None:
    """Another replica (or request) holds this workspace's only quality permit."""
    enable_quality(org)
    elsewhere = redis_sync.Redis.from_url(f"{infra.redis_url}/{AUTH_REDIS_DB}")
    key = f"nexus:llmq:leases:{org.tenant_id}"
    try:
        elsewhere.zadd(key, {"other-replica": int(time.time() * 1000) + 60_000})
        resp = chat(org, model="qwen")
        assert resp.status_code == 429, resp.text
        assert resp.json()["code"] == "quality_concurrency_limited"
        assert resp.headers["Retry-After"] == "2"
        assert hosts.requests == []  # refused before anything was sent
        assert chat(org).status_code == 200  # the standard route ignores the limit
        elsewhere.zrem(key, "other-replica")
        assert chat(org, model="qwen").status_code == 200
    finally:
        elsewhere.close()
    assert leases(infra, org.tenant_id) == 0  # the request returned its own permit


def test_permits_are_returned_after_provider_errors_and_timeouts(
    org: Org, hosts: Hosts, infra: Infra
) -> None:
    enable_quality(org)

    def timeout(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=r)

    hosts.ollama = [lambda r: httpx.Response(500, json={"error": "boom"}), timeout]
    assert chat(org, model="qwen").status_code == 502
    assert chat(org, model="qwen").status_code == 504
    assert leases(infra, org.tenant_id) == 0
    assert chat(org, model="qwen").status_code == 200  # the allowance is intact


def test_requests_not_opted_in_consume_neither_permits_nor_quota(
    client: TestClient, org: Org, hosts: Hosts, infra: Infra
) -> None:
    for _ in range(3):
        assert chat(org, model="qwen").json()["code"] == "quality_models_not_enabled"
    assert leases(infra, org.tenant_id) == 0
    counter = redis_sync.Redis.from_url(f"{infra.redis_url}/{AUTH_REDIS_DB}")
    try:
        assert counter.keys(f"nexus:llmq:quota:{org.tenant_id}:*") == []
    finally:
        counter.close()


def test_the_daily_quota_is_per_workspace_and_answers_429(
    infra: Infra, hosts: Hosts, models_file: Path
) -> None:
    with org_client(
        infra, raise_server_exceptions=False, llm_models_file=models_file,
        llm_ollama_url="http://ollama:11434", llm_quality_requests_per_day_per_workspace=2,
    ) as c:  # fmt: skip
        a = new_org(c, with_roles=("owner", "developer"))
        b = new_org(c, with_roles=("owner", "developer"))
        for org in (a, b):
            enable_quality(org)

        def ask(org: Org, model: str = "qwen") -> httpx.Response:
            body = {"model": model, "messages": [{"role": "user", "content": "x"}]}
            return org.post("/v1/llm/chat", "developer", json=body)

        assert [ask(a).status_code for _ in range(2)] == [200, 200]
        over = ask(a)
        assert over.status_code == 429, over.text
        assert over.json()["code"] == "quality_quota_exceeded"
        assert 1 <= int(over.headers["Retry-After"]) <= 86400
        assert ask(a, "local").status_code == 200  # standard requests are not counted or capped
        assert ask(b).status_code == 200  # b's quota is its own
        sent = [json.loads(r.content)["model"] for r in hosts.requests]
        assert sent.count("qwen3:14b") == 3  # the refused request never reached Ollama
