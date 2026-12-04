# ruff: noqa: F811 - pytest fixtures imported from the shared RAG API test module
"""The Python client (``sdk/python/nexus_client.py``) against the real API (Phase 10, ADR-0049).

The client talks to the in-process app through the test client's transport: real routing,
authentication, authorization, ingestion worker and RAG; nothing is mocked inside the API.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from nexus.modules.gateway.providers.base import ProviderResult
from nexus.modules.gateway.providers.fake import FakeProvider
from tests.integration.mgmt_support import Org, new_org
from tests.integration.test_documents_ingestion import worker_app  # noqa: F401
from tests.integration.test_rag_api import (  # noqa: F401
    PLAN,
    _release_result_subscriptions,
    client,
    fake,
    infra,
    models_file,
    upstream,
)

SDK = Path(__file__).parents[3] / "sdk" / "python" / "nexus_client.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("nexus_client", SDK)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["nexus_client"] = module
    spec.loader.exec_module(module)
    return module


nexus_client = _load()


@pytest.fixture
def org(client: Any) -> Org:
    return new_org(client, with_roles=("owner", "member"))


def sdk(client: Any, secret: str) -> Any:
    # The test client is an httpx.Client bound to the app; reuse its transport.
    return nexus_client.NexusClient("http://testserver", secret, transport=client._transport)


def test_upload_wait_and_ask_with_an_api_key(client: Any, org: Org, fake: FakeProvider) -> None:
    secret = org.api_key("member", name="ci")["secret"]
    fake._script = [ProviderResult("It moves to the ninth of March [S1].", "stop", 40, 9)]
    with sdk(client, secret) as nexus:
        assert "testserver" in repr(nexus)
        assert secret not in repr(nexus)
        doc = nexus.upload_document("plan.md", PLAN)
        ready = nexus.wait_until_ready(doc["id"], timeout=60, interval=0.2)
        assert ready["ingestion"]["status"] == "ready"
        assert doc["id"] in [d["id"] for d in nexus.list_documents()["items"]]
        result = nexus.ask("When does the launch move?")
        assert result["answer"]["status"] == "answered"
        assert any(c["cited"] for c in result["citations"])
        sources = nexus.ask("When does the launch move?", mode="retrieve")
        assert sources["answer"]["status"] == "not_generated"
        assert {m["model"] for m in nexus.models()} >= {"echo"}
        nexus.delete_document(doc["id"])


def test_errors_carry_the_problem_code(client: Any, org: Org) -> None:
    secret = org.api_key("member", name="ci")["secret"]
    with sdk(client, secret) as nexus:
        with pytest.raises(nexus_client.NexusAPIError) as missing:
            nexus.get_document("00000000-0000-4000-8000-000000000000")
        assert missing.value.status == 404
        assert missing.value.code
        assert secret not in str(missing.value)
    with sdk(client, "nx_invalid") as bad, pytest.raises(nexus_client.NexusAPIError) as denied:
        bad.list_documents()
    assert denied.value.status == 401


def test_a_key_is_required() -> None:
    with pytest.raises(ValueError, match="API key"):
        nexus_client.NexusClient("http://x", "")
