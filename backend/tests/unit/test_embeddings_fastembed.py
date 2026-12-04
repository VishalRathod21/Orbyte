"""G2.3 units: the FastEmbed adapter, model pinning, offline loading, configuration and wiring.

No model is loaded here: FastEmbed is replaced by a recording fake through the adapter's
``model_factory`` seam, and model caches are small files whose digests are pinned by a test spec.
The real model is exercised by ``test_embeddings_real_model.py`` when a verified cache is given.
"""

from __future__ import annotations

import hashlib
import math
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nexus.cli import (
    AGENT_RESUME_WORKER_ARGS,
    AGENT_WORKER_ARGS,
    EMBEDDING_WORKER_ARGS,
    check_embedding_worker,
)
from nexus.core.config import ConfigurationError, EmbeddingProvider
from nexus.core.vectorstore import collection_name
from nexus.modules.documents import embeddings, repository
from nexus.modules.documents.embeddings import (
    BGE_SMALL_EN_V15,
    MAX_BATCH,
    ONNX_THREADS,
    EmbeddingError,
    EmbeddingModelUnavailableError,
    FakeEmbedder,
    FastEmbedEmbedder,
    ModelFile,
    ModelSpec,
    build_embedder,
    verify_model_files,
)
from nexus.modules.documents.ingestion import DocumentIngestor, IngestionError
from nexus.modules.documents.retrieval import ChunkRetriever
from nexus.tasks.documents import process_embedder
from tests.conftest import build_settings

DIM = 384


# ================================================================== helpers


class RecordingModel:
    """Stands in for ``fastembed.TextEmbedding``: deterministic vectors, every call recorded."""

    def __init__(self, dim: int = DIM, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.dim = dim
        self.batches: list[list[str]] = []
        self.call_options: list[dict[str, Any]] = []

    def embed(
        self, documents: Sequence[str], batch_size: int = 256, parallel: int | None = None
    ) -> Iterable[Any]:
        self.batches.append(list(documents))
        self.call_options.append({"batch_size": batch_size, "parallel": parallel})
        for text in documents:
            seed = hashlib.sha256(text.encode()).digest()
            # Deliberately NOT unit length: the adapter must normalize.
            yield [(seed[i % 32] - 127.5) * 3.0 for i in range(self.dim)]


class Factory:
    def __init__(self, dim: int = DIM) -> None:
        self.dim = dim
        self.models: list[RecordingModel] = []

    def __call__(self, **kwargs: Any) -> RecordingModel:
        model = RecordingModel(self.dim, **kwargs)
        self.models.append(model)
        return model


def _make_cache(root: Path, files: dict[str, bytes]) -> tuple[ModelSpec, Path]:
    spec = ModelSpec(
        name="BAAI/bge-small-en-v1.5",
        model_id=BGE_SMALL_EN_V15.model_id,
        dim=DIM,
        hf_repo=BGE_SMALL_EN_V15.hf_repo,
        revision=BGE_SMALL_EN_V15.revision,
        files={
            name: ModelFile(len(data), hashlib.sha256(data).hexdigest())
            for name, data in files.items()
        },
    )
    snapshot = spec.snapshot_dir(root)
    snapshot.mkdir(parents=True)
    for name, data in files.items():
        (snapshot / name).write_bytes(data)
    return spec, snapshot


FILES = {"model_optimized.onnx": b"onnx-bytes" * 100, "tokenizer.json": b'{"t": 1}'}


@pytest.fixture
def cache(tmp_path: Path) -> tuple[ModelSpec, Path]:
    return _make_cache(tmp_path / "models", FILES)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any socket creation fails the test: proves a code path never reaches the network."""

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _embedder(spec: ModelSpec, root: Path, factory: Factory) -> FastEmbedEmbedder:
    return FastEmbedEmbedder(root, spec=spec, model_factory=factory)


# ================================================================== pinned model


def test_the_approved_model_is_pinned() -> None:
    spec = BGE_SMALL_EN_V15
    assert (spec.name, spec.dim) == ("BAAI/bge-small-en-v1.5", 384)
    assert spec.hf_repo == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert len(spec.revision) == 40
    assert set(spec.files) == {
        "model_optimized.onnx", "tokenizer.json", "config.json", "special_tokens_map.json",
        "tokenizer_config.json",
    }  # fmt: skip
    assert spec.files["model_optimized.onnx"] == ModelFile(
        66_465_124, "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431"
    )
    assert (ONNX_THREADS, MAX_BATCH) == (4, 8)


def test_model_id_fits_the_schema_and_gets_its_own_collection() -> None:
    model_id = BGE_SMALL_EN_V15.model_id
    # Migration 0014's CHECK on document_ingestions.embedding_model.
    import re

    assert re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", model_id)
    real = collection_name(model_id, 384)
    assert real == "nexus_chunks__fastembed_baai_bge_small_en_v1_5__d384"
    assert real != collection_name(FakeEmbedder.model_id, FakeEmbedder.dim)
    assert real != collection_name(model_id, 768)


def test_snapshot_dir_follows_the_hub_cache_layout(tmp_path: Path) -> None:
    assert BGE_SMALL_EN_V15.snapshot_dir(tmp_path) == (
        tmp_path / "models--Qdrant--bge-small-en-v1.5-onnx-Q" / "snapshots"
        / BGE_SMALL_EN_V15.revision
    )  # fmt: skip


# ================================================================== lazy loading


def test_construction_loads_nothing(cache: tuple[ModelSpec, Path], tmp_path: Path) -> None:
    spec, _ = cache
    factory = Factory()
    embedder = _embedder(spec, tmp_path / "models", factory)
    assert not embedder.loaded
    assert factory.models == []
    assert (embedder.model_id, embedder.dim) == (BGE_SMALL_EN_V15.model_id, 384)


def test_first_embed_loads_once_then_reuses(cache: tuple[ModelSpec, Path], tmp_path: Path) -> None:
    spec, snapshot = cache
    factory = Factory()
    embedder = _embedder(spec, tmp_path / "models", factory)
    embedder.embed(["one"])
    embedder.embed(["two", "three"])
    embedder.embed(["four"])
    assert embedder.loaded
    assert len(factory.models) == 1
    kwargs = factory.models[0].kwargs
    assert kwargs["model_name"] == "BAAI/bge-small-en-v1.5"
    assert kwargs["threads"] == 4  # explicit, never the default
    assert kwargs["providers"] == ["CPUExecutionProvider"]  # CPU only
    assert kwargs["specific_model_path"] == str(snapshot)  # the verified files, no lookup
    assert kwargs["local_files_only"] is True


def test_concurrent_first_calls_load_a_single_model(
    cache: tuple[ModelSpec, Path], tmp_path: Path
) -> None:
    spec, _ = cache
    factory = Factory()
    embedder = _embedder(spec, tmp_path / "models", factory)
    barrier = threading.Barrier(8)

    def work() -> None:
        barrier.wait()
        embedder.embed(["same"])

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(factory.models) == 1


def test_the_embeddings_module_imports_fastembed_only_when_the_model_loads() -> None:
    """The embeddings module and the embedder's construction never import FastEmbed themselves.

    This is a property of our module only. qdrant-client imports FastEmbed's libraries on its own in
    every process that talks to Qdrant (ADR-0026), so no claim is made about whole processes; the
    model itself is loaded only by ``embed`` (see the lazy-loading tests above).
    """
    code = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            "from nexus.modules.documents.embeddings import FastEmbedEmbedder, build_embedder",
            "FastEmbedEmbedder(Path('/nonexistent'))",
            "mods = ('fastembed', 'onnxruntime', 'huggingface_hub', 'qdrant_client')",
            "bad = sorted(m for m in mods if m in sys.modules)",
            "assert not bad, bad",
        ]
    )
    result = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr[-2000:]


# ================================================================== output


def test_vectors_are_384_dimensional_unit_vectors(
    cache: tuple[ModelSpec, Path], tmp_path: Path
) -> None:
    spec, _ = cache
    vectors = _embedder(spec, tmp_path / "models", Factory()).embed(["alpha", "beta", "gamma"])
    assert len(vectors) == 3
    for vector in vectors:
        assert len(vector) == DIM
        assert all(isinstance(v, float) for v in vector)
        assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-9)


def test_empty_input_does_not_load_the_model(cache: tuple[ModelSpec, Path], tmp_path: Path) -> None:
    spec, _ = cache
    factory = Factory()
    assert _embedder(spec, tmp_path / "models", factory).embed([]) == []
    assert factory.models == []


@pytest.mark.parametrize("bad", ["a single string", [b"bytes"], [1]])
def test_non_text_input_is_refused(cache: tuple[ModelSpec, Path], tmp_path: Path, bad: Any) -> None:
    spec, _ = cache
    with pytest.raises(TypeError):
        _embedder(spec, tmp_path / "models", Factory()).embed(bad)


@pytest.mark.parametrize("total", [1, 7, 8, 9, 16, 17, 100])
def test_inference_batches_never_exceed_eight(
    cache: tuple[ModelSpec, Path], tmp_path: Path, total: int
) -> None:
    spec, _ = cache
    factory = Factory()
    texts = [f"text {i}" for i in range(total)]
    vectors = _embedder(spec, tmp_path / "models", factory).embed(texts)
    model = factory.models[0]
    assert all(1 <= len(batch) <= 8 for batch in model.batches)
    assert [t for batch in model.batches for t in batch] == texts  # order kept
    assert all(o == {"batch_size": 8, "parallel": None} for o in model.call_options)
    assert len(vectors) == total


def test_query_and_document_embeddings_are_the_same_function(
    cache: tuple[ModelSpec, Path], tmp_path: Path
) -> None:
    """Same model, preprocessing and normalization: equal text gives an equal vector, whether it
    is embedded alone (a query) or inside a batch of chunks (ingestion)."""
    spec, _ = cache
    embedder = _embedder(spec, tmp_path / "models", Factory())
    chunks = [f"chunk {i}" for i in range(11)] + ["the launch moves to March"]
    (query_vector,) = embedder.embed(["the launch moves to March"])
    assert embedder.embed(chunks)[-1] == query_vector


def test_model_returning_the_wrong_dimension_is_an_error(
    cache: tuple[ModelSpec, Path], tmp_path: Path
) -> None:
    spec, _ = cache
    with pytest.raises(EmbeddingError, match="383 dimensions, not 384"):
        _embedder(spec, tmp_path / "models", Factory(dim=383)).embed(["x"])


class _BrokenModel(RecordingModel):
    def __init__(self, rows: list[list[float]]) -> None:
        super().__init__()
        self.rows = rows

    def embed(
        self, documents: Sequence[str], batch_size: int = 256, parallel: int | None = None
    ) -> Iterable[Any]:
        return iter(self.rows)


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([[float("nan")] * DIM], "non-finite"),
        ([[0.0] * DIM], "zero vector"),
        ([[1.0] * DIM, [1.0] * DIM], "different number"),
    ],
)
def test_malformed_model_output_is_an_error(
    cache: tuple[ModelSpec, Path], tmp_path: Path, rows: list[list[float]], message: str
) -> None:
    spec, _ = cache
    embedder = FastEmbedEmbedder(
        tmp_path / "models", spec=spec, model_factory=lambda **_: _BrokenModel(rows)
    )
    with pytest.raises(EmbeddingError, match=message):
        embedder.embed(["x"])


def test_a_failing_model_load_is_reported_without_details(
    cache: tuple[ModelSpec, Path], tmp_path: Path
) -> None:
    spec, _ = cache

    def boom(**_: Any) -> Any:
        raise RuntimeError("secret internal path /x/y")

    embedder = FastEmbedEmbedder(tmp_path / "models", spec=spec, model_factory=boom)
    with pytest.raises(EmbeddingModelUnavailableError) as raised:
        embedder.embed(["x"])
    assert "RuntimeError" in str(raised.value)
    assert "/x/y" not in str(raised.value)
    assert not embedder.loaded


# ================================================================== offline only


def test_missing_model_files_are_refused_without_any_download(
    tmp_path: Path, no_network: None
) -> None:
    """An empty cache: nothing is fetched and the model factory is not even called, because the
    files are verified first."""
    factory = Factory()
    embedder = FastEmbedEmbedder(tmp_path / "empty", model_factory=factory)
    with pytest.raises(EmbeddingModelUnavailableError, match="not in the cache"):
        embedder.embed(["hello"])
    assert factory.models == []
    assert not (tmp_path / "empty").exists()  # nothing created either


def test_the_default_factory_with_a_missing_cache_never_reaches_the_network(
    tmp_path: Path, no_network: None
) -> None:
    with pytest.raises(EmbeddingModelUnavailableError):
        FastEmbedEmbedder(tmp_path / "empty").embed(["hello"])


def test_an_incomplete_cache_is_refused(tmp_path: Path) -> None:
    spec, snapshot = _make_cache(tmp_path / "models", FILES)
    (snapshot / "tokenizer.json").unlink()
    factory = Factory()
    with pytest.raises(EmbeddingModelUnavailableError, match=r"missing: tokenizer\.json"):
        _embedder(spec, tmp_path / "models", factory).embed(["x"])
    assert factory.models == []


@pytest.mark.parametrize("change", ["same_size", "truncated"])
def test_an_altered_model_file_is_refused(tmp_path: Path, change: str) -> None:
    spec, snapshot = _make_cache(tmp_path / "models", FILES)
    original = FILES["model_optimized.onnx"]
    altered = original[:-1] + b"X" if change == "same_size" else original[:-5]
    (snapshot / "model_optimized.onnx").write_bytes(altered)
    factory = Factory()
    with pytest.raises(EmbeddingModelUnavailableError, match="does not match its pinned digest"):
        _embedder(spec, tmp_path / "models", factory).embed(["x"])
    assert factory.models == []


def test_another_revision_in_the_cache_is_not_used(tmp_path: Path) -> None:
    """Files of an unpinned revision (e.g. a newer upstream 'main') are never picked up."""
    root = tmp_path / "models"
    other = root / "models--Qdrant--bge-small-en-v1.5-onnx-Q" / "snapshots" / ("0" * 40)
    other.mkdir(parents=True)
    for name, data in FILES.items():
        (other / name).write_bytes(data)
    with pytest.raises(EmbeddingModelUnavailableError):
        verify_model_files(BGE_SMALL_EN_V15, root)


def test_verification_returns_the_snapshot(cache: tuple[ModelSpec, Path], tmp_path: Path) -> None:
    spec, snapshot = cache
    assert verify_model_files(spec, tmp_path / "models") == snapshot


# ================================================================== configuration


def test_embeddings_are_off_unless_configured() -> None:
    settings = build_settings()
    assert settings.embedding_provider is None
    assert build_embedder(settings) is None


def test_fake_provider_builds_the_fake_outside_staging_and_production() -> None:
    assert isinstance(build_embedder(build_settings(embedding_provider="fake")), FakeEmbedder)


@pytest.mark.parametrize("env", ["staging", "production"])
def test_fake_embeddings_are_rejected_in_staging_and_production(env: str) -> None:
    with pytest.raises(ValidationError, match="fake is not allowed in staging/production"):
        build_settings(env=env, log_format="json", embedding_provider="fake")


def test_build_embedder_refuses_the_fake_when_deployed_even_without_validation() -> None:
    settings = build_settings(embedding_provider="fake").model_copy(update={"env": "production"})
    with pytest.raises(ConfigurationError, match="not allowed in staging/production"):
        build_embedder(settings)


def test_fastembed_requires_an_absolute_cache_dir(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="requires NEXUS_EMBEDDING_CACHE_DIR"):
        build_settings(embedding_provider="fastembed")
    with pytest.raises(ValidationError, match="absolute path"):
        build_settings(embedding_provider="fastembed", embedding_cache_dir="relative/models")
    with pytest.raises(ValidationError, match="only used with"):
        build_settings(embedding_cache_dir=str(tmp_path))
    with pytest.raises(ValidationError):
        build_settings(embedding_provider="openai")  # no other provider, and no fallback


def test_fastembed_settings_build_a_lazy_real_embedder(tmp_path: Path) -> None:
    settings = build_settings(embedding_provider="fastembed", embedding_cache_dir=str(tmp_path))
    embedder = build_embedder(settings)
    assert isinstance(embedder, FastEmbedEmbedder)
    assert embedder.cache_dir == tmp_path
    assert not embedder.loaded


def test_the_worker_process_reuses_one_embedder_per_configuration(tmp_path: Path) -> None:
    settings = build_settings(embedding_provider="fastembed", embedding_cache_dir=str(tmp_path))
    first = process_embedder(settings)
    assert first is process_embedder(settings)
    assert first is process_embedder(build_settings(
        embedding_provider="fastembed", embedding_cache_dir=str(tmp_path)
    ))  # fmt: skip
    assert process_embedder(build_settings()) is None


# ================================================================== worker roles


GENERAL_WORKER = ["--concurrency=4", "--queues=default,evals"]
INGEST_WORKER = sorted(EMBEDDING_WORKER_ARGS)
AGENT_WORKER = sorted(AGENT_WORKER_ARGS)
AGENT_RESUME_WORKER = sorted(AGENT_RESUME_WORKER_ARGS)


def test_a_worker_without_embedding_settings_starts_with_any_arguments() -> None:
    check_embedding_worker(build_settings(), GENERAL_WORKER)


@pytest.mark.parametrize(
    "extra",
    [
        GENERAL_WORKER,
        ["--queues=ingest", "--concurrency=4", "--pool=threads"],
        ["--queues=ingest,default", "--concurrency=1", "--pool=threads"],
        ["--queues=ingest", "--concurrency=1", "--pool=prefork"],
        # G3.5 C: the ingest-worker must also consume the range chain of large documents.
        ["--queues=ingest", "--concurrency=1", "--pool=threads"],
        ["--queues=ingest_bulk", "--concurrency=1", "--pool=threads"],
        ["--queues=ingest,ingest_bulk,default", "--concurrency=1", "--pool=threads"],
        # Phase 5: the agent-worker shape is exact too.
        ["--queues=default,agents,evals", "--concurrency=1", "--pool=threads"],
        ["--queues=agents", "--concurrency=4", "--pool=threads"],
        ["--queues=agents", "--concurrency=1", "--pool=prefork"],
        ["--queues=agents,default", "--concurrency=1", "--pool=threads"],
        # Milestone 2.1: resumes have their own pool; no worker consumes both agent queues
        # (RabbitMQ would reserve one message per queue for it).
        ["--queues=agents_priority,agents", "--concurrency=1", "--pool=threads"],
        ["--queues=agents,agents_priority", "--concurrency=1", "--pool=threads"],
        ["--queues=agents_priority,default", "--concurrency=1", "--pool=threads"],
        ["--queues=agents_priority", "--concurrency=2", "--pool=threads"],
        ["--queues=agents_priority", "--concurrency=1", "--pool=prefork"],
    ],
)
def test_only_the_single_process_ingest_worker_may_embed(extra: list[str]) -> None:
    with pytest.raises(
        ConfigurationError,
        match="only the dedicated ingest-worker, agent-worker or agent-resume-worker",
    ):
        check_embedding_worker(build_settings(embedding_provider="fake"), extra)


@pytest.mark.parametrize("shape", [AGENT_WORKER, AGENT_RESUME_WORKER])
def test_the_single_process_agent_workers_may_embed(shape: list[str]) -> None:
    check_embedding_worker(build_settings(embedding_provider="fake"), shape)


def test_ingest_worker_refuses_to_start_without_a_verified_cache(tmp_path: Path) -> None:
    settings = build_settings(embedding_provider="fastembed", embedding_cache_dir=str(tmp_path))
    with pytest.raises(ConfigurationError, match="embedding-model-pull"):
        check_embedding_worker(settings, INGEST_WORKER)


def test_ingest_worker_starts_with_a_verified_cache(
    cache: tuple[ModelSpec, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, _ = cache
    monkeypatch.setattr(embeddings, "BGE_SMALL_EN_V15", spec)
    settings = build_settings(
        embedding_provider="fastembed", embedding_cache_dir=str(tmp_path / "models")
    )
    check_embedding_worker(settings, INGEST_WORKER)


# ================================================================== ingestion and retrieval


class _RecordingVectors:
    def __init__(self) -> None:
        self.upserts: list[dict[str, Any]] = []

    async def upsert_chunks(self, tenant_id: uuid.UUID, **kwargs: Any) -> None:
        self.upserts.append({"tenant_id": tenant_id, **kwargs})


def _ingestor(vectors: Any, embedder: Any) -> DocumentIngestor:
    storage: Any = object()  # never read by these tests
    return DocumentIngestor(storage, vectors, embedder, chunk_size=1200, chunk_overlap=150)


async def test_ingestion_without_an_embedder_fails_before_touching_anything() -> None:
    def no_transaction() -> Any:
        raise AssertionError("no database work without an embedder")

    with pytest.raises(IngestionError) as raised:
        await _ingestor(None, None).ingest(uuid.uuid4(), uuid.uuid4(), no_transaction)
    assert (raised.value.code, raised.value.retryable) == ("embedding_not_configured", False)


async def test_ingestion_embeds_in_batches_of_at_most_eight(
    cache: tuple[ModelSpec, Path], tmp_path: Path
) -> None:
    spec, _ = cache
    factory = Factory()
    embedder = _embedder(spec, tmp_path / "models", factory)
    vectors = _RecordingVectors()
    tenant, document = uuid.uuid4(), uuid.uuid4()
    rows = [
        {"id": uuid.uuid4(), "chunk_index": i, "content": f"chunk number {i}"} for i in range(150)
    ]
    await _ingestor(vectors, embedder)._index(tenant, document, embedder, chunks=rows)
    assert max(len(b) for b in factory.models[0].batches) <= 8
    assert len(factory.models) == 1  # one load for the whole document
    points = [c for u in vectors.upserts for c in u["chunks"]]
    assert [p.chunk_index for p in points] == list(range(150))
    assert all(len(p.vector) == DIM for p in points)
    assert {(u["embedding_model"], u["dim"], u["tenant_id"]) for u in vectors.upserts} == {
        (BGE_SMALL_EN_V15.model_id, DIM, tenant)
    }


async def test_a_document_started_with_another_model_is_never_mixed(
    cache: tuple[ModelSpec, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document whose first attempt froze the fake model is refused by the real embedder,
    before anything is read or embedded."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from nexus.modules.documents import repository as repo

    spec, _ = cache
    factory = Factory()
    embedder = _embedder(spec, tmp_path / "models", factory)
    state = SimpleNamespace(status="processing", deleted=False, storage_key="k", content_sha256="0")
    frozen = SimpleNamespace(
        embedding_model="fake-hash-v1", embedding_dim=64, chunk_size=1200, chunk_overlap=150,
        attempts=2,
    )  # fmt: skip

    async def lock(session: Any, document_id: uuid.UUID) -> Any:
        return state

    async def start(session: Any, document_id: uuid.UUID, **kwargs: Any) -> Any:
        assert (kwargs["embedding_model"], kwargs["embedding_dim"]) == (spec.model_id, DIM)
        return frozen  # COALESCE kept the first attempt's values

    monkeypatch.setattr(repo, "lock_ingestion", lock)
    monkeypatch.setattr(repo, "start_attempt", start)

    @asynccontextmanager
    async def transaction() -> Any:
        yield None

    with pytest.raises(IngestionError) as raised:
        await _ingestor(_RecordingVectors(), embedder).ingest(
            uuid.uuid4(), uuid.uuid4(), transaction
        )
    assert (raised.value.code, raised.value.retryable) == ("embedding_model_changed", False)
    assert factory.models == []  # the model was never even loaded


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (EmbeddingModelUnavailableError("missing"), "embedding_model_unavailable"),
        (EmbeddingError("broken"), "embedding_failed"),
    ],
)
async def test_embedding_failures_are_final_ingestion_errors(error: Exception, code: str) -> None:
    class Failing:
        model_id, dim = BGE_SMALL_EN_V15.model_id, DIM

        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            raise error

    vectors = _RecordingVectors()
    rows = [{"id": uuid.uuid4(), "chunk_index": 0, "content": "x"}]
    with pytest.raises(IngestionError) as raised:
        await _ingestor(vectors, Failing())._index(
            uuid.uuid4(), uuid.uuid4(), Failing(), chunks=rows
        )
    assert (raised.value.code, raised.value.retryable) == (code, False)
    assert vectors.upserts == []  # nothing indexed, no fallback model


async def test_retrieval_embeds_the_prepared_query_with_the_same_embedder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []
    excluded = [uuid.uuid4()]

    async def quarantined(session: Any, **_: Any) -> list[uuid.UUID]:
        return excluded

    monkeypatch.setattr(repository, "quarantined_documents", quarantined)

    class Recording(FakeEmbedder):
        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            seen.append(list(texts))
            return super().embed(texts)

    class SearchedError(Exception):
        pass

    class Vectors:
        async def search(self, tenant_id: uuid.UUID, **kwargs: Any) -> list[Any]:
            assert tenant_id == P.tenant_id
            assert (kwargs["embedding_model"], kwargs["dim"]) == ("fake-hash-v1", 64)
            assert kwargs["vector"] == FakeEmbedder().embed(["launch\ndate"])[0]
            # G2.10: quarantined documents are excluded from the search itself.
            assert kwargs["exclude_documents"] == excluded
            raise SearchedError  # the rest (tenant-scoped chunk loading) is covered by integration

    class P:
        tenant_id = uuid.uuid4()

        def tenant_context(self) -> None:
            return None

    class Db:
        @asynccontextmanager
        async def scoped(self, ctx: Any) -> AsyncIterator[None]:
            yield None

    db: Any = Db()
    retriever = ChunkRetriever(db, Vectors(), Recording())  # type: ignore[arg-type]
    # BOM and CRLF are normalized exactly as document text is before chunking.
    with pytest.raises(SearchedError):
        await retriever.retrieve(P(), "﻿launch\r\ndate  ")  # type: ignore[arg-type]
    assert seen == [["launch\ndate"]]


def test_provider_enum_has_no_external_options() -> None:
    assert {p.value for p in EmbeddingProvider} == {"fastembed", "fake"}


# ================================================================== download job and CLI


def _fake_download(files: dict[str, bytes], calls: list[dict[str, Any]], spec: ModelSpec) -> Any:
    def snapshot_download(**kwargs: Any) -> str:
        calls.append(kwargs)
        snapshot = spec.snapshot_dir(Path(kwargs["cache_dir"]))
        snapshot.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (snapshot / name).write_bytes(data)
        return str(snapshot)

    return snapshot_download


def test_pull_downloads_only_the_pinned_files_and_verifies_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    spec, _ = _make_cache(tmp_path / "reference", FILES)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(huggingface_hub, "snapshot_download", _fake_download(FILES, calls, spec))
    factory = Factory()
    snapshot = embeddings.pull_model(tmp_path / "cache", spec=spec, model_factory=factory)
    assert snapshot == spec.snapshot_dir(tmp_path / "cache")
    (call,) = calls
    assert call["repo_id"] == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert call["revision"] == BGE_SMALL_EN_V15.revision  # never a moving branch
    assert call["allow_patterns"] == sorted(FILES)
    assert len(factory.models) == 1  # the job also proves the model loads and embeds


def test_pull_fails_when_the_download_does_not_match_the_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    spec, _ = _make_cache(tmp_path / "reference", FILES)
    tampered = {**FILES, "tokenizer.json": b'{"t": 2}'}
    monkeypatch.setattr(huggingface_hub, "snapshot_download", _fake_download(tampered, [], spec))
    factory = Factory()
    with pytest.raises(EmbeddingModelUnavailableError, match=r"tokenizer.json"):
        embeddings.pull_model(tmp_path / "cache", spec=spec, model_factory=factory)
    assert factory.models == []


def test_cli_verify_reports_a_verified_cache(
    cache: tuple[ModelSpec, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    from nexus import cli

    spec, snapshot = cache
    monkeypatch.setattr(embeddings, "BGE_SMALL_EN_V15", spec)
    cli.main(["embedding-model", "verify", "--cache-dir", str(tmp_path / "models")])
    out = capsys.readouterr().out
    assert out.startswith("OK BAAI/bge-small-en-v1.5 (384 dimensions)")
    assert str(snapshot) in out


@pytest.mark.parametrize("cache_dir", ["relative/models", "EMPTY"])
def test_cli_verify_fails_for_a_relative_or_empty_cache(
    tmp_path: Path, cache_dir: str, no_network: None
) -> None:
    from nexus import cli

    target = str(tmp_path / "empty") if cache_dir == "EMPTY" else cache_dir
    with pytest.raises(SystemExit) as raised:
        cli.main(["embedding-model", "verify", "--cache-dir", target])
    assert raised.value.code not in (0, None)


# ================================================================== no telemetry (G2.6)


@pytest.mark.parametrize(("preset", "expected"), [(None, "1"), ("0", "0")])
def test_importing_nexus_switches_onnx_runtime_telemetry_off(
    preset: str | None, expected: str
) -> None:
    """ONNX Runtime contacts Microsoft's telemetry collector unless ORT_DISABLE_TELEMETRY=1
    (observed in the G2.6 review). Importing nexus sets it before ONNX Runtime can load; an
    explicit operator value is respected."""
    import os

    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    if preset is not None:
        env["ORT_DISABLE_TELEMETRY"] = preset
    code = "import os, nexus.core.vectorstore; print(os.environ['ORT_DISABLE_TELEMETRY'])"
    result = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
        env=env,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip() == expected


def test_the_image_disables_onnx_runtime_telemetry() -> None:
    dockerfile = Path(__file__).resolve().parents[3] / "deploy" / "docker" / "backend.Dockerfile"
    assert "ORT_DISABLE_TELEMETRY=1" in dockerfile.read_text(encoding="utf-8")
