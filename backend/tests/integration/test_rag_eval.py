"""G2.5: RAG retrieval evaluation with the real BGE model over the production path (opt-in).

Runs only when ``NEXUS_RAG_EVAL_CACHE`` names a verified model cache (``nexus embedding-model
verify --cache-dir DIR``). Nothing is downloaded. Everything else is the integration test
infrastructure (throwaway PostgreSQL, Qdrant, RabbitMQ, Redis, SeaweedFS containers), so no
production data is touched:

1. two workspaces are created through the API;
2. every dataset document is uploaded through ``POST /v1/documents`` and ingested by an in-process
   worker with the real embedder (``NEXUS_EMBEDDING_PROVIDER=fastembed``), then put in its dataset
   state: deleted via ``DELETE``, pending (never published), or failed after its vectors were
   written (the worker's final ``set_ready`` is made to fail for that document only);
3. every question is asked through ``POST /v1/rag/query`` (``mode=retrieve``, ``limit=10``,
   ``NEXUS_RAG_MIN_SCORE=0``) as a member of the question's workspace;
4. results are scored (``tests/rag_eval/metrics.py``) and written as JSON and Markdown to
   ``NEXUS_RAG_EVAL_OUTPUT`` (default ``evals/results``).

The test fails on any errored question, any tenant/state violation, any inaccurate citation
offset, or a metric below its regression floor. No case is skipped.
"""

from __future__ import annotations

import gc
import json
import os
import platform
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from fastapi.testclient import TestClient

from nexus.core.async_runner import runner
from nexus.core.config import Settings
from nexus.modules.documents import repository as documents_repo
from nexus.modules.documents.chunking import chunk_text, normalize
from nexus.modules.documents.embeddings import BGE_SMALL_EN_V15, verify_model_files
from nexus.tasks.app import create_celery_app, declare_dead_letter_topology
from tests.integration.auth_support import Infra
from tests.integration.conftest import (
    PostgresInfo,
    QdrantServer,
    S3Info,
    qdrant_settings,
    s3_settings,
)
from tests.integration.mgmt_support import Org, new_org, org_client
from tests.integration.test_documents_ingestion import _purge_ingest_queue, wait_for_status
from tests.rag_eval.metrics import (
    KS,
    Dataset,
    QuestionResult,
    Retrieved,
    aggregate,
    load_dataset,
    score_distributions,
    score_question,
    threshold_sweep,
)

CACHE = os.environ.get("NEXUS_RAG_EVAL_CACHE")
REPO = Path(__file__).resolve().parents[3]
# G2.8: another dataset in the same format can be selected (e.g. rag_adversarial_v1.json).
DATASET = (
    REPO / "evals" / "datasets" / os.environ.get("NEXUS_RAG_EVAL_DATASET", "rag_retrieval_v1.json")
)
OUTPUT = Path(os.environ.get("NEXUS_RAG_EVAL_OUTPUT", REPO / "evals" / "results"))
SIZE = Settings.model_fields["ingest_chunk_size"].default
OVERLAP = Settings.model_fields["ingest_chunk_overlap"].default
LIMIT = 10
THRESHOLDS = [round(0.30 + i * 0.01, 2) for i in range(51)]  # 0.30 .. 0.80
# Regression floors, set below the first measured values (see docs/rag-evaluation.md):
# measured hit@5 1.0, recall@5 1.0, MRR 0.944; weakest best-relevant score 0.600; strongest top
# score of an unanswerable question 0.614. The score bounds catch model or pipeline drift.
FLOORS = {"hit_rate@5": 0.95, "recall@5": 0.90, "mrr": 0.85}
MIN_BEST_RELEVANT = 0.55  # every answerable question keeps a relevant chunk at least this strong
MAX_UNANSWERABLE_TOP = 0.70  # no unanswerable question matches anything this strongly
WORKER_REDIS_DB = 6

pytestmark = pytest.mark.skipif(not CACHE, reason="NEXUS_RAG_EVAL_CACHE not set (opt-in)")


# ================================================================== fixtures


def _embedding() -> dict[str, Any]:
    return {"embedding_provider": "fastembed", "embedding_cache_dir": str(CACHE)}


@pytest.fixture(scope="module")
def eval_worker(
    rabbitmq_url: str, redis_url: str, migrated_postgres: PostgresInfo, s3: S3Info,
    qdrant: QdrantServer,
) -> Iterator[Celery]:  # fmt: skip
    assert CACHE is not None
    verify_model_files(BGE_SMALL_EN_V15, Path(CACHE))  # the pinned files, or no evaluation
    settings = s3_settings(
        s3,
        database_url=migrated_postgres.app_url,
        redis_url=f"{redis_url}/{WORKER_REDIS_DB}",
        celery_broker_url=rabbitmq_url,
        celery_result_backend=f"{redis_url}/1",
        **_embedding(),
        **qdrant_settings(qdrant, "admin"),
    )
    app = create_celery_app(settings)
    app.loader.import_default_modules()
    import celery.contrib.testing.tasks  # noqa: F401  (registers celery.ping for start_worker)

    declare_dead_letter_topology(app)
    _purge_ingest_queue(app)
    try:
        with start_worker(app, pool="solo", perform_ping_check=True, shutdown_timeout=60):
            yield app
            gc.collect()
    finally:
        _purge_ingest_queue(app)
        runner.close()


@pytest.fixture
def infra(
    migrated_postgres: PostgresInfo, s3: S3Info, redis_url: str, rabbitmq_url: str
) -> Iterator[Infra]:
    env = Infra(migrated_postgres, s3, redis_url, rabbitmq_url)
    env.flush_redis()
    yield env
    env.flush_redis()


@pytest.fixture
def client(infra: Infra, qdrant: QdrantServer, eval_worker: Celery) -> Iterator[TestClient]:
    with org_client(
        infra, raise_server_exceptions=False, rag_min_score=0.0, **_embedding(),
        **qdrant_settings(qdrant, "read_only"),
    ) as c:  # fmt: skip
        yield c


# ================================================================== corpus setup


def _upload(org: Org, filename: str, text: str) -> str:
    content_type = "text/markdown" if filename.endswith(".md") else "text/plain"
    resp = org.client.post(
        "/v1/documents", params={"filename": filename}, content=text.encode(),
        headers={**org["member"].headers, "Content-Type": content_type},
    )  # fmt: skip
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _load_corpus(
    data: Dataset, orgs: dict[str, Org], monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    """Upload every document and bring it into its dataset state. Returns key -> document id."""
    ids: dict[str, str] = {}
    fail_ids: set[uuid.UUID] = set()
    original_set_ready = documents_repo.set_ready

    async def set_ready(session: Any, document_id: uuid.UUID, **kwargs: Any) -> Any:
        if document_id in fail_ids:
            raise RuntimeError("evaluation: fail this ingestion after its vectors were written")
        return await original_set_ready(session, document_id, **kwargs)

    monkeypatch.setattr(documents_repo, "set_ready", set_ready)
    for doc in data.documents:
        org = orgs[doc.workspace]
        service = org.client.app.state.documents  # type: ignore[attr-defined]
        if doc.state in {"pending", "failed"}:
            dispatcher, service.dispatcher = service.dispatcher, None  # upload, don't publish
            try:
                ids[doc.key] = _upload(org, doc.filename, doc.text)
            finally:
                service.dispatcher = dispatcher
            if doc.state == "failed":
                fail_ids.add(uuid.UUID(ids[doc.key]))
                resp = org.post(f"/v1/documents/{ids[doc.key]}/ingestion", "member")
                assert resp.status_code in {200, 202}, resp.text
                wait_for_status(org, ids[doc.key], "failed", timeout=180)
            continue
        ids[doc.key] = _upload(org, doc.filename, doc.text)
        wait_for_status(org, ids[doc.key], "ready", timeout=180)
        if doc.review:  # G3.3: the real review endpoint, as an owner
            resp = org.post(
                f"/v1/documents/{ids[doc.key]}/trust", "owner", json={"decision": doc.review}
            )
            assert resp.status_code == 200, resp.text
        if doc.state == "deleted":
            assert org.delete(f"/v1/documents/{ids[doc.key]}", "member").status_code == 204
    return ids


# ================================================================== the evaluation


def test_rag_retrieval_evaluation(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    data = load_dataset(DATASET)
    workspaces = sorted({d.workspace for d in data.documents})
    orgs = {ws: new_org(client, with_roles=("owner", "member", "viewer")) for ws in workspaces}
    started = time.monotonic()
    ids = _load_corpus(data, orgs, monkeypatch)
    ingest_seconds = time.monotonic() - started
    by_id = {doc_id: data.doc(key) for key, doc_id in ids.items()}
    chunks = {
        d.key: chunk_text(normalize(d.text), size=SIZE, overlap=OVERLAP) for d in data.documents
    }
    offset_errors: list[str] = []
    results: list[QuestionResult] = []
    for question in data.questions:
        org = orgs[question.workspace]
        t0 = time.perf_counter()
        resp = org.post(
            "/v1/rag/query", "member",
            json={"question": question.question, "mode": "retrieve", "limit": LIMIT},
        )  # fmt: skip
        latency = (time.perf_counter() - t0) * 1000
        if resp.status_code != 200:
            failed = QuestionResult(question, [], error=f"HTTP {resp.status_code}: {resp.text}")
            results.append(failed)
            continue
        body = resp.json()
        retrieved = []
        for c in body["citations"]:
            doc = by_id.get(c["document_id"])
            if doc is None:  # an id this run did not create: must never happen
                retrieved.append(Retrieved("?", "?", c["chunk_index"], "", c["score"]))
                continue
            local = chunks[doc.key][c["chunk_index"]]
            if (c["char_start"], c["char_end"]) != (
                local.start,
                local.end,
            ) or not local.text.startswith(c["excerpt"]):
                offset_errors.append(f"{question.id}: {doc.key}#{c['chunk_index']}")
            retrieved.append(
                Retrieved(doc.key, doc.workspace, c["chunk_index"], local.text, c["score"])
            )
        result = score_question(question, retrieved)
        result.latency_ms = latency
        results.append(result)

    totals = aggregate(results)
    report: dict[str, Any] = {
        "dataset": {"name": data.name, "version": data.version,
                    "documents": len(data.documents), "questions": len(data.questions)},
        "run": {
            "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "embedding_model": BGE_SMALL_EN_V15.model_id,
            "model_revision": BGE_SMALL_EN_V15.revision,
            "path": "HTTP /v1/rag/query (mode=retrieve) over PostgreSQL RLS + Qdrant, "
                    "documents ingested by the worker",
            "limit": LIMIT, "min_score": 0.0, "chunk_size": SIZE, "chunk_overlap": OVERLAP,
            "host": f"{platform.system()} {platform.release()} {platform.machine()}",
            "python": platform.python_version(),
            "corpus_setup_seconds": round(ingest_seconds, 1),
            "query_latency_ms": {
                "median": round(sorted(r.latency_ms or 0 for r in results)[len(results) // 2], 1),
                "max": round(max(r.latency_ms or 0 for r in results), 1),
            },
        },
        "aggregate": totals,
        "by_category": {
            cat: aggregate([r for r in results if r.question.category == cat])
            for cat in sorted({q.category for q in data.questions})
        },
        "score_distributions": score_distributions(results),
        "threshold_sweep": threshold_sweep(results, THRESHOLDS),
        "offset_errors": offset_errors,
        "questions": [_question_row(r) for r in results],
    }  # fmt: skip
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / f"{data.name}.json").write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    (OUTPUT / f"{data.name}.md").write_text(_markdown(report), "utf-8")

    assert [r.question.id for r in results if r.error] == [], "errored questions"
    assert [(r.question.id, r.violations) for r in results if r.violations] == []
    assert offset_errors == []
    if data.name != "rag_retrieval_v1":
        return  # floors and score bounds were measured on v1 only; other sets are reported
    assert totals["hit_rate"][5] >= FLOORS["hit_rate@5"]
    assert totals["recall"][5] >= FLOORS["recall@5"]
    assert totals["mrr"] >= FLOORS["mrr"]
    dist = report["score_distributions"]
    assert dist["best_relevant_per_answerable_question"]["n"] == totals["answerable"]
    assert dist["best_relevant_per_answerable_question"]["min"] >= MIN_BEST_RELEVANT
    assert dist["top_score_per_unanswerable_question"]["max"] <= MAX_UNANSWERABLE_TOP


def _question_row(r: QuestionResult) -> dict[str, Any]:
    relevant_scores = [
        i.score for i in r.retrieved
        if any(e.doc == i.doc and e.contains in i.text for e in r.question.relevant)
    ]  # fmt: skip
    return {
        "id": r.question.id,
        "category": r.question.category,
        "workspace": r.question.workspace,
        "question": r.question.question,
        "error": r.error,
        "latency_ms": round(r.latency_ms, 1) if r.latency_ms is not None else None,
        "recall": r.recall, "precision": r.precision, "hit": r.hit,
        "reciprocal_rank": r.reciprocal_rank,
        "top_score": round(r.top_score, 4) if r.top_score is not None else None,
        "best_relevant_score": round(max(relevant_scores), 4) if relevant_scores else None,
        "violations": r.violations,
        "retrieved": [
            {"doc": i.doc, "chunk": i.chunk_index, "score": round(i.score, 4),
             "relevant": any(e.doc == i.doc and e.contains in i.text for e in r.question.relevant)}
            for i in r.retrieved
        ],
    }  # fmt: skip


def _fmt(value: Any) -> str:
    return "-" if value is None else (f"{value:.3f}" if isinstance(value, float) else str(value))


def _markdown(report: dict[str, Any]) -> str:
    agg, run = report["aggregate"], report["run"]
    lines = [
        f"# RAG retrieval evaluation: {report['dataset']['name']}",
        "",
        f"- Run: {run['timestamp_utc']} on {run['host']}, Python {run['python']}",
        f"- Model: `{run['embedding_model']}` (revision `{run['model_revision'][:8]}`)",
        f"- Path: {run['path']}; limit {run['limit']}, min score {run['min_score']}",
        f"- Corpus: {report['dataset']['documents']} documents, "
        f"{report['dataset']['questions']} questions; setup {run['corpus_setup_seconds']} s; "
        f"query latency median {run['query_latency_ms']['median']} ms "
        f"(max {run['query_latency_ms']['max']} ms, in-process test client)",
        f"- Errors: {agg['errors']}; isolation/state violations: {agg['violations']}; "
        f"citation offset errors: {len(report['offset_errors'])}",
        "",
        "## Aggregate (answerable questions)",
        "",
        "| Metric | " + " | ".join(f"@{k}" for k in KS) + " |",
        "|---|" + "---|" * len(KS),
    ]
    for name in ("recall", "precision", "hit_rate"):
        lines.append(f"| {name} | " + " | ".join(_fmt(agg[name][k]) for k in KS) + " |")
    lines += ["", f"MRR: {_fmt(agg['mrr'])} over {agg['answerable']} answerable questions.", ""]
    lines += ["## By category", "", "| Category | Questions | Hit@1 | Hit@5 | Recall@5 | MRR |",
              "|---|---|---|---|---|---|"]  # fmt: skip
    for cat, a in report["by_category"].items():
        lines.append(
            f"| {cat} | {a['questions']} | {_fmt(a['hit_rate'][1])} | {_fmt(a['hit_rate'][5])} | "
            f"{_fmt(a['recall'][5])} | {_fmt(a['mrr'])} |"
        )
    dist = report["score_distributions"]
    lines += ["", "## Score distributions (cosine)", "", "| Set | n | min | median | max |",
              "|---|---|---|---|---|"]  # fmt: skip
    for name, d in dist.items():
        lines.append(
            f"| {name} | {d['n']} | {_fmt(d['min'])} | {_fmt(d['median'])} | {_fmt(d['max'])} |"
        )
    lines += ["", "## Threshold sweep (selected)", "",
              "| min score | answerable hit@10 | recall@5 | answerable losing all evidence | "
              "unanswerable correctly empty | irrelevant chunks passing |",
              "|---|---|---|---|---|---|"]  # fmt: skip
    for row in report["threshold_sweep"]:
        if round(row["threshold"] * 100) % 5 == 0:
            lines.append(
                f"| {row['threshold']:.2f} | {_fmt(row['answerable_hit_rate_at_10'])} | "
                f"{_fmt(row['answerable_recall_at_5'])} | {row['answerable_losing_all_evidence']} "
                f"| {row['unanswerable_correctly_empty']}/{row['unanswerable_total']} | "
                f"{row['irrelevant_chunks_passing']} |"
            )
    lines += ["", "## Per question", "",
              "| id | category | hit@1 | hit@5 | RR | top score | best relevant | violations |",
              "|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for q in report["questions"]:
        lines.append(
            f"| {q['id']} | {q['category']} | {_fmt(q['hit'].get(1))} | {_fmt(q['hit'].get(5))} "
            f"| {_fmt(q['reciprocal_rank'])} | {_fmt(q['top_score'])} | "
            f"{_fmt(q['best_relevant_score'])} | {len(q['violations'])} |"
        )
    return "\n".join(lines) + "\n"
