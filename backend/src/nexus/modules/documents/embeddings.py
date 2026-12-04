"""Embedding interface, the local FastEmbed model and the deterministic fake (G2.2, G2.3, ADR-0026).

* :class:`FastEmbedEmbedder` is the real embedder: ``BAAI/bge-small-en-v1.5`` (384 dimensions)
  through FastEmbed 0.9.1 on ONNX Runtime, CPU only, approved by the G2.3 benchmark. It loads
  lazily on first use, exactly once per process, from a cache that a separate Linux download job
  has filled (``nexus embedding-model pull``). Before loading, every model file is checked against
  pinned sizes and SHA-256 digests, and FastEmbed is handed the verified directory directly, so a
  runtime process can never download anything: a missing or altered file is an error, not a fetch.
* :class:`FakeEmbedder` hashes words into 64 dimensions. Offline and deterministic, for tests and
  local development only; settings refuse it in staging and production.

Ingestion and retrieval call the same :meth:`Embedder.embed`, so documents and queries always get
the same model, the same preprocessing (no instruction prefix: optional for bge v1.5) and the
same normalization. Each model writes to its own vector collection (the name includes the model id
and size), so vectors of two models are never mixed.

``embed`` is synchronous and CPU-bound; async callers run it with ``asyncio.to_thread``.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from nexus.core.config import ConfigurationError, EmbeddingProvider, Settings

_WORD_RE: Final = re.compile(r"\w+", re.UNICODE)


class Embedder(Protocol):
    model_id: str
    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One unit-length vector of ``dim`` floats per text, in order."""
        ...


class EmbeddingError(Exception):
    """Embedding failed. ``code`` is fixed and safe to record or log; nothing else is."""

    code = "embedding_failed"


class EmbeddingModelUnavailableError(EmbeddingError):
    """The model files are missing, incomplete or altered. Retrying cannot help."""

    code = "embedding_model_unavailable"


# ================================================================== fake


class FakeEmbedder:
    model_id = "fake-hash-v1"
    dim = 64

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for word in _WORD_RE.findall(text.lower()):
            digest = hashlib.sha256(word.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "big") % self.dim
            vector[bucket] += 1.0 if digest[4] & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vector))
        if norm == 0.0:
            vector[0] = 1.0  # no words: a fixed unit vector, still deterministic
            return vector
        return [v / norm for v in vector]


# ================================================================== FastEmbed


@dataclass(frozen=True, slots=True)
class ModelFile:
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """One approved model, pinned to an exact upstream revision and exact file contents."""

    name: str  # FastEmbed's model name
    model_id: str  # recorded on ingestions and vector payloads; part of the collection name
    dim: int
    hf_repo: str  # the ONNX export FastEmbed uses for ``name``
    revision: str
    files: dict[str, ModelFile]

    def snapshot_dir(self, cache_dir: Path) -> Path:
        """Where ``huggingface_hub`` puts this revision under ``cache_dir`` (its cache layout)."""
        folder = "models--" + self.hf_repo.replace("/", "--")
        return cache_dir / folder / "snapshots" / self.revision


# The only approved model (G2.3 benchmark). Digests are those the G2.3 benchmark downloaded and
# verified; the download job refuses anything else, so an upstream change can never slip in.
BGE_SMALL_EN_V15: Final = ModelSpec(
    name="BAAI/bge-small-en-v1.5",
    model_id="fastembed/BAAI/bge-small-en-v1.5",
    dim=384,
    hf_repo="Qdrant/bge-small-en-v1.5-onnx-Q",
    revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
    files={
        "model_optimized.onnx": ModelFile(
            66_465_124, "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431"
        ),
        "tokenizer.json": ModelFile(
            711_396, "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66"
        ),
        "config.json": ModelFile(
            706, "13582bcf2effc85b7bf3d3f5532e686bc1c9ce86bb009d10f0ec33cbe92299dd"
        ),
        "special_tokens_map.json": ModelFile(
            695, "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a"
        ),
        "tokenizer_config.json": ModelFile(
            1_242, "0b29c7bfc889e53b36d9dd3e686dd4300f6525110eaa98c76a5dafceb2029f53"
        ),
    },
)

# ONNX Runtime threads, always explicit: inside a CPU-limited container the default sizes its pool
# from every host CPU and latency became erratic in the benchmark (p95 up to 58 ms instead of 23).
# The default; NEXUS_EMBEDDING_THREADS overrides it per process (G3.5 C).
ONNX_THREADS: Final = 4
MAX_THREADS: Final = 32
# Texts per inference call. Peak memory grows with the batch and is not returned afterwards;
# 4 to 8 was also the fastest per chunk in the benchmark.
MAX_BATCH: Final = 8
_HASH_BLOCK: Final = 1024 * 1024


class _TextModel(Protocol):
    def embed(
        self, documents: Sequence[str], batch_size: int = ..., parallel: int | None = ...
    ) -> Iterable[Any]: ...


ModelFactory = Callable[..., _TextModel]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(_HASH_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def verify_model_files(spec: ModelSpec, cache_dir: Path) -> Path:
    """The verified snapshot directory, or :class:`EmbeddingModelUnavailableError`.

    Checks that every pinned file is present with its exact size and SHA-256 digest. Reads only:
    nothing is downloaded, created or repaired. Messages name files, never contents.
    """
    snapshot = spec.snapshot_dir(cache_dir)
    missing = [name for name in spec.files if not (snapshot / name).is_file()]
    if missing:
        raise EmbeddingModelUnavailableError(
            f"model {spec.name} is not in the cache (missing: {', '.join(sorted(missing))}); "
            "run the model download job"
        )
    for name, expected in spec.files.items():
        path = snapshot / name
        if path.stat().st_size != expected.size or _sha256(path) != expected.sha256:
            raise EmbeddingModelUnavailableError(
                f"model file {name} of {spec.name} does not match its pinned digest"
            )
    return snapshot


def _fastembed_factory(**kwargs: Any) -> _TextModel:
    # Imported here rather than at module level so that importing this module stays cheap. Note that
    # qdrant-client imports FastEmbed's *libraries* on its own in every process that talks to Qdrant
    # (ADR-0026); what only the embedding processes pay for is the model, loaded below.
    # The verified path below already bypasses every cache lookup and download. These defaults only
    # matter if huggingface_hub has not been imported yet; Compose sets HF_HUB_OFFLINE process-wide.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")  # see nexus/__init__.py
    import onnxruntime  # type: ignore[import-untyped]  # noqa: PLC0415
    from fastembed import TextEmbedding  # noqa: PLC0415

    if os.environ["ORT_DISABLE_TELEMETRY"] == "1":
        onnxruntime.disable_telemetry_events()  # also off at the API level, before the session
    model: _TextModel = TextEmbedding(**kwargs)
    return model


class FastEmbedEmbedder:
    """The approved local model. Thread-safe; loads once, on the first ``embed`` call."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        spec: ModelSpec = BGE_SMALL_EN_V15,
        model_factory: ModelFactory = _fastembed_factory,
        threads: int = ONNX_THREADS,
    ) -> None:
        if (
            isinstance(threads, bool)
            or not isinstance(threads, int)
            or not 1 <= threads <= MAX_THREADS
        ):
            raise ConfigurationError(f"embedding threads must be between 1 and {MAX_THREADS}")
        self.spec = spec
        self.threads = threads
        self.model_id = spec.model_id
        self.dim = spec.dim
        self.cache_dir = cache_dir
        self._factory = model_factory
        self._model: _TextModel | None = None
        self._load_lock = threading.Lock()
        # One inference at a time per process: memory stays at the measured single-batch peak,
        # and ONNX Runtime already spreads each call over ONNX_THREADS threads.
        self._run_lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _ensure_loaded(self) -> _TextModel:
        model = self._model
        if model is not None:
            return model
        with self._load_lock:
            if self._model is None:
                snapshot = verify_model_files(self.spec, self.cache_dir)
                try:
                    self._model = self._factory(
                        model_name=self.spec.name,
                        cache_dir=str(self.cache_dir),
                        threads=self.threads,
                        providers=["CPUExecutionProvider"],
                        # The verified directory itself: FastEmbed skips every cache lookup and
                        # download and loads these exact files.
                        specific_model_path=str(snapshot),
                        local_files_only=True,
                    )
                except EmbeddingError:
                    raise
                except Exception as exc:
                    raise EmbeddingModelUnavailableError(
                        f"model {self.spec.name} could not be loaded ({type(exc).__name__})"
                    ) from None
            return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if isinstance(texts, str) or not all(isinstance(t, str) for t in texts):
            raise TypeError("texts must be a sequence of strings")
        if not texts:
            return []
        model = self._ensure_loaded()
        vectors: list[list[float]] = []
        with self._run_lock:
            for start in range(0, len(texts), MAX_BATCH):
                batch = list(texts[start : start + MAX_BATCH])
                try:
                    # parallel=None: no extra processes, ONNX Runtime threading only.
                    output = list(model.embed(batch, batch_size=MAX_BATCH, parallel=None))
                except Exception as exc:
                    raise EmbeddingError(f"embedding failed ({type(exc).__name__})") from None
                if len(output) != len(batch):
                    raise EmbeddingError("the model returned a different number of vectors")
                vectors.extend(self._unit_vector(row) for row in output)
        return vectors

    def _unit_vector(self, row: Any) -> list[float]:
        values = [float(v) for v in getattr(row, "tolist", lambda: row)()]
        if len(values) != self.dim:
            raise EmbeddingError(f"the model returned {len(values)} dimensions, not {self.dim}")
        if not all(math.isfinite(v) for v in values):
            raise EmbeddingError("the model returned a non-finite value")
        norm = math.sqrt(sum(v * v for v in values))
        if norm == 0.0:
            raise EmbeddingError("the model returned a zero vector")
        # FastEmbed already normalizes this model's output; normalizing here makes unit length a
        # guarantee of this adapter, identical for documents and queries.
        return [v / norm for v in values]


# ================================================================== download job


def pull_model(
    cache_dir: Path,
    *,
    spec: ModelSpec = BGE_SMALL_EN_V15,
    model_factory: ModelFactory = _fastembed_factory,
) -> Path:
    """Download the pinned revision into ``cache_dir`` and verify it (the one-off Linux job).

    Downloads only the pinned files of the pinned revision, then checks sizes and digests and runs
    one embedding to prove the model loads and returns ``spec.dim`` dimensions. Raises on any
    failure, so the job reports success only for a complete, verified cache.
    """
    from huggingface_hub import snapshot_download  # noqa: PLC0415 - the download job only

    snapshot_download(
        repo_id=spec.hf_repo,
        revision=spec.revision,
        cache_dir=str(cache_dir),
        allow_patterns=sorted(spec.files),
    )
    snapshot = verify_model_files(spec, cache_dir)
    embedder = FastEmbedEmbedder(cache_dir, spec=spec, model_factory=model_factory)
    (vector,) = embedder.embed(["model download verification"])
    if len(vector) != spec.dim:
        raise EmbeddingModelUnavailableError("the downloaded model returned the wrong size")
    return snapshot


# ================================================================== selection


def build_embedder(settings: Settings) -> Embedder | None:
    """The process's embedder from settings (``None`` when embeddings are not configured).

    Constructing it never loads the model. The fake is refused in staging and production here as
    well as by settings validation.
    """
    provider = settings.embedding_provider
    if provider is None:
        return None
    if provider is EmbeddingProvider.FAKE:
        if settings.is_deployed:
            raise ConfigurationError("the fake embedder is not allowed in staging/production")
        return FakeEmbedder()
    if settings.embedding_cache_dir is None:  # settings validation already requires it
        raise ConfigurationError("NEXUS_EMBEDDING_CACHE_DIR is required for fastembed")
    return FastEmbedEmbedder(settings.embedding_cache_dir, threads=settings.embedding_threads)
