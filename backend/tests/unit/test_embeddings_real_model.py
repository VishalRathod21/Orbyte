"""G2.3: the real approved model, loaded offline from an existing verified cache.

Skipped unless ``NEXUS_TEST_FASTEMBED_CACHE`` names a cache that already holds the pinned files
(for example one filled by ``nexus embedding-model pull``). Nothing is ever downloaded: sockets
are blocked for the whole test.
"""

from __future__ import annotations

import math
import os
import socket
from pathlib import Path
from typing import Any

import pytest

from nexus.modules.documents.embeddings import (
    BGE_SMALL_EN_V15,
    FastEmbedEmbedder,
    verify_model_files,
)

CACHE = os.environ.get("NEXUS_TEST_FASTEMBED_CACHE")
pytestmark = pytest.mark.skipif(not CACHE, reason="NEXUS_TEST_FASTEMBED_CACHE not set")


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_real_model_loads_offline_and_ranks_relevant_text_first(no_network: None) -> None:
    assert CACHE is not None
    cache = Path(CACHE)
    verify_model_files(BGE_SMALL_EN_V15, cache)
    embedder = FastEmbedEmbedder(cache)
    documents = [
        "The product launch moves to the ninth of March after the supplier review.",
        "Quarterly revenue grew in every region, led by the northern sales team.",
        "The security audit found two medium issues in the payment service.",
    ] * 4  # 12 texts: more than one inference batch of 8
    vectors = embedder.embed(documents)
    assert embedder.loaded
    assert len(vectors) == 12
    for vector in vectors:
        assert len(vector) == 384
        assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-6)
    (query,) = embedder.embed(["When is the launch?"])
    scores = [_cosine(query, v) for v in vectors[:3]]
    assert scores.index(max(scores)) == 0
    # A query embeds exactly like the same text inside a batch of documents.
    (alone,) = embedder.embed([documents[2]])
    # (Padding inside a batch may change the last float digits, nothing more.)
    assert max(abs(x - y) for x, y in zip(alone, vectors[2], strict=True)) < 1e-4


def test_real_model_loads_after_qdrant_client_imported_fastembed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The api and ingest-worker order: a Qdrant client is constructed at startup (qdrant-client
    imports FastEmbed's libraries then), and the model loads later on first use."""
    import asyncio
    import sys

    from nexus.core.vectorstore import create_qdrant_client
    from tests.conftest import build_settings

    assert CACHE is not None
    client = create_qdrant_client(
        build_settings(
            qdrant_url="http://127.0.0.1:1", qdrant_api_key="k" * 32, qdrant_access="read_only"
        )
    )
    assert "fastembed" in sys.modules  # qdrant-client's own import (ADR-0026)
    embedder = FastEmbedEmbedder(Path(CACHE))
    loaded_before = embedder.loaded
    with monkeypatch.context() as patch:
        patch.setattr(socket, "create_connection", _refuse)
        patch.setattr(socket.socket, "connect", _refuse)
        (vector,) = embedder.embed(["after qdrant-client"])
    assert not loaded_before
    assert embedder.loaded
    assert len(vector) == 384
    asyncio.run(client.close())


def _refuse(*_: Any, **__: Any) -> Any:
    raise AssertionError("network access attempted")
