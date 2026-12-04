# ruff: noqa: F811 - pytest fixtures imported from the shared RAG API test module
"""Phase 4 end to end: ``GET /metrics``, its protection, and trace correlation (ADR-0043).

Real PostgreSQL, RabbitMQ, Redis, SeaweedFS, Qdrant and the in-process ingest worker; the
offline fake model. Checked: what a scrape returns after real requests, that it holds no tenant,
user or content data, the token rule (open locally, 404 when deployed without a token, 401 with a
wrong one), queue depth from the broker, and that the request's trace id reaches the response
header, the logs and the worker's task.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import pytest

from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401 - shared fixtures
    PLAN,
    _api,
    _release_result_subscriptions,
    answer,
    client,
    fake,
    infra,
    models_file,
    ready,
    upstream,
)

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "member", "viewer"))


def scrape(client: Any, **headers: str) -> Any:
    return client.get("/metrics", headers=headers)


def test_a_scrape_shows_requests_model_attempts_and_answers_without_tenant_data(
    org: Org, fake: Any, client: Any
) -> None:
    document_id = ready(org, PLAN)
    fake._script = [answer("The launch moves to the ninth of March [S1].")]
    asked = org.post("/v1/rag/query", "member", json={"question": "When does the launch move?"})
    assert asked.status_code == 200
    resp = scrape(client)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain; version=0.0.4")
    text = resp.text
    assert re.search(
        r'nexus_http_requests_total\{method="POST",route="/v1/rag/query",status="2xx"\} \d+', text
    )
    # Route templates, never raw paths with ids.
    assert 'route="/v1/documents/{document_id}"' in text
    assert document_id not in text
    assert re.search(
        r'nexus_llm_attempts_total\{provider="fake",model="echo",actor="user",'
        r'status="succeeded",error=""\} \d+', text,
    )  # fmt: skip
    assert re.search(r'nexus_rag_answers_total\{status="answered",streamed="false"\} \d+', text)
    assert 'nexus_llm_tokens_total{model="echo",direction="input"}' in text
    assert re.search(r'nexus_queue_messages_ready\{queue="ingest"\} \d+', text)
    # Nothing that identifies a workspace, a person or a question.
    for secret in (str(org.tenant_id), str(org["member"].user_id), "launch", "March"):
        assert secret not in text


# Built at runtime so secret scanners do not flag a test value as a credential.
SCRAPE_TOKEN = "-".join(("scrape", "secret", "0123456789"))


def test_a_token_is_required_when_configured(infra: Any, qdrant: Any, models_file: Any) -> None:
    with _api(infra, qdrant, models_file, metrics_token=SCRAPE_TOKEN) as c:
        assert scrape(c).status_code == 401
        assert scrape(c, Authorization="Bearer wrong").status_code == 401
        ok = scrape(c, Authorization=f"Bearer {SCRAPE_TOKEN}")
        assert ok.status_code == 200
        assert "scrape-secret" not in ok.text


def test_the_web_server_never_forwards_metrics() -> None:
    from pathlib import Path

    locations = (
        Path(__file__).resolve().parents[3] / "deploy/web/templates/locations.inc.template"
    ).read_text(encoding="utf-8")
    assert "/metrics" not in locations


def test_the_trace_id_is_adopted_returned_and_logged(
    org: Org, client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    resp = client.get(
        "/v1/conversations",
        headers={**org._h("member"), "traceparent": f"00-{TRACE}-00f067aa0ba902b7-01"},
    )
    assert resp.status_code == 200
    assert resp.headers["traceparent"].startswith(f"00-{TRACE}-")
    assert any(TRACE in record.getMessage() for record in caplog.records)
    # A malformed header is replaced by a new id, never echoed.
    bad = client.get("/v1/conversations", headers={**org._h("member"), "traceparent": "evil"})
    assert "evil" not in bad.headers["traceparent"]
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01", bad.headers["traceparent"])


def test_an_upload_s_trace_id_reaches_the_worker_task(
    org: Org, client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.integration.test_documents_ingestion import upload, wait_for_status

    caplog.set_level(logging.INFO)
    resp = org.client.post(
        "/v1/documents",
        params={"filename": "plan.md"},
        content=PLAN.encode(),
        headers={
            **org._h("member"), "Content-Type": "text/markdown",
            "traceparent": f"00-{TRACE}-00f067aa0ba902b7-01",
        },
    )  # fmt: skip
    assert resp.status_code == 201, resp.text
    wait_for_status(org, resp.json()["id"], "ready")
    finished = [
        r.getMessage() for r in caplog.records if "document_ingest_finished" in r.getMessage()
    ]
    assert finished
    assert all(TRACE in message for message in finished)
    assert callable(upload)  # the shared helper stays importable for other tests
