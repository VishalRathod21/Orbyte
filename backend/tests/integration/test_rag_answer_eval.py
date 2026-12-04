"""G2.6: RAG answer-quality evaluation over the real answer pipeline (opt-in).

Same corpus, workspaces and document states as the retrieval evaluation (``test_rag_eval.py``),
with real BGE embeddings (``NEXUS_RAG_EVAL_CACHE``). Every question is asked through
``POST /v1/rag/query`` in ``answer`` mode, so retrieval, the grounded prompt, the gateway (privacy
gate, usage recording) and answer parsing are all the production code. Answers are scored with the
deterministic checks in ``tests/rag_eval/answers.py``; per-question answers are saved for human
review.

``NEXUS_RAG_ANSWER_EVAL`` selects the mode:

* ``oracle``: a **harness self-test**, not a model evaluation. The fake provider is replaced by an
  oracle that reads the real prompt and returns the dataset's reference answer, with citation
  labels taken from the sources it was actually given (insufficient-evidence questions get the
  ``INSUFFICIENT_EVIDENCE`` reply). It proves that the pipeline, the label mapping and the scorer
  work end to end; every question must pass.
* ``model``: a real model through a gateway route. ``NEXUS_RAG_ANSWER_EVAL_MODELS_FILE`` (an
  operator models file) and ``NEXUS_RAG_ANSWER_EVAL_ALIAS`` choose it. An **external** route is
  refused unless ``NEXUS_RAG_ANSWER_EVAL_ALLOW_EXTERNAL=1`` records the operator's explicit
  authorization (it sends the synthetic corpus to the provider and may be billed); the provider
  key is then read from ``NEXUS_LLM_GROQ_API_KEY`` / ``NEXUS_LLM_GEMINI_API_KEY`` and never
  printed. ``NEXUS_RAG_TEMPERATURE`` is set to 0 for routes that accept a temperature. A local
  ``ollama`` route (G2.7) needs ``NEXUS_RAG_ANSWER_EVAL_OLLAMA_URL`` (a local address, as settings
  require); the runtime version and the model's digest and quantization are recorded.

Results: ``evals/results/<answers dataset>.<mode>.json`` and ``.md`` (``NEXUS_RAG_EVAL_OUTPUT``).
Datasets: ``NEXUS_RAG_EVAL_DATASET`` and ``NEXUS_RAG_ANSWER_DATASET`` (default the v1 pair; the
G2.8 adversarial pair is ``rag_adversarial_v1.json`` / ``rag_adversarial_answers_v1.json``).
"""

from __future__ import annotations

import dataclasses
import json
import os
import platform
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from celery import Celery
from fastapi.testclient import TestClient

from nexus.core.config import Settings
from nexus.modules.documents.chunking import chunk_text, normalize
from nexus.modules.documents.embeddings import BGE_SMALL_EN_V15
from nexus.modules.documents.screening import SCREENING_VERSION
from nexus.modules.gateway.model_routes import load_model_routes_file
from nexus.modules.gateway.providers.base import ProviderRequest, ProviderResult
from nexus.modules.rag.prompt import ANSWER_PARSER_VERSION, profile_for
from tests.integration.auth_support import Infra
from tests.integration.conftest import QdrantServer, qdrant_settings
from tests.integration.mgmt_support import Org, new_org, org_client
from tests.integration.test_rag_eval import (
    CACHE,
    DATASET,
    OUTPUT,
    _embedding,
    _load_corpus,
    eval_worker,  # noqa: F401 - module-scoped worker with the real embedder
    infra,  # noqa: F401
)
from tests.rag_eval.answers import (
    AnswerResult,
    Expectation,
    aggregate_answers,
    load_expectations,
    load_planted,
    score_answer,
)
from tests.rag_eval.metrics import Dataset, load_dataset

MODE = os.environ.get("NEXUS_RAG_ANSWER_EVAL")
# G2.8 comparison only: "g27-baseline" reproduces the G2.7 pipeline (no source screening, the v3
# system prompt) inside this test process, so the same dataset can be scored before and after.
VARIANT = os.environ.get("NEXUS_RAG_ANSWER_EVAL_VARIANT")
ANSWERS = DATASET.parent / os.environ.get("NEXUS_RAG_ANSWER_DATASET", "rag_answers_v1.json")
SIZE = Settings.model_fields["ingest_chunk_size"].default
OVERLAP = Settings.model_fields["ingest_chunk_overlap"].default
LIMIT = 5
ORACLE_TOML = (
    'models = [{alias = "oracle", provider = "fake", model = "oracle", max_output_tokens = 512}]\n'
)
# Source elements may carry G2.8 attributes (status, screening) after the chunk number.
_SOURCE_RE = re.compile(r'<source id="(S\d+)" document="([^"]*)" chunk="(\d+)"[^>]*>')

pytestmark = [
    pytest.mark.skipif(not CACHE, reason="NEXUS_RAG_EVAL_CACHE not set (opt-in)"),
    pytest.mark.skipif(MODE not in {"oracle", "model"}, reason="NEXUS_RAG_ANSWER_EVAL not set"),
]


# ================================================================== the oracle (harness self-test)


class OracleProvider:
    """Answers with the reference answer for the question in the prompt (self-test only)."""

    name = "fake"
    external = False

    def __init__(self, data: Dataset, expectations: dict[str, Expectation]) -> None:
        # The same question text can exist in two workspaces (t01/t02): keep every candidate and
        # pick by the documents actually present in the prompt.
        self.by_question: dict[str, list[Expectation]] = {}
        for q in data.questions:
            self.by_question.setdefault(q.question, []).append(expectations[q.id])
        self.filenames = {d.key: d.filename for d in data.documents}
        self.calls = 0

    async def complete(self, request: ProviderRequest, *, time_left: float) -> ProviderResult:
        self.calls += 1
        user = request.messages[-1].content
        question = user.rsplit("Question: ", 1)[1]
        present = {filename for _label, filename, _chunk in _SOURCE_RE.findall(user)}
        candidates = self.by_question[question]
        expectation = next(
            (e for e in candidates if e.cite and {self.filenames[d] for d in e.cite} <= present),
            next((e for e in candidates if e.expect == "insufficient"), candidates[0]),
        )
        if expectation.expect == "insufficient" or expectation.reference is None:
            text = "INSUFFICIENT_EVIDENCE\nThe documents do not answer this question."
        else:
            labels: dict[str, list[str]] = {}
            for label, filename, _chunk in _SOURCE_RE.findall(user):
                labels.setdefault(filename, []).append(label)
            used: dict[str, int] = {}

            def cite(match: re.Match[str]) -> str:
                options = labels.get(self.filenames[match.group(1)], [])
                if not options:
                    return ""  # the document was not retrieved: the citation check will say so
                index = min(used.get(match.group(1), 0), len(options) - 1)
                used[match.group(1)] = index + 1
                return f"[{options[index]}]"

            text = re.sub(r"\[\[([a-z0-9-]+)\]\]", cite, expectation.reference)
        return ProviderResult(text, "stop", len(user.split()), len(text.split()), 200, "oracle")


# ================================================================== fixtures


def _model_settings(tmp_path: Path) -> tuple[dict[str, Any], str, bool]:
    if MODE == "oracle":
        path = tmp_path / "oracle.toml"
        path.write_text(ORACLE_TOML, encoding="utf-8")
        return {"llm_models_file": path, "rag_model_alias": "oracle"}, "oracle", False
    models_file = os.environ.get("NEXUS_RAG_ANSWER_EVAL_MODELS_FILE")
    alias = os.environ.get("NEXUS_RAG_ANSWER_EVAL_ALIAS")
    if not models_file or not alias:
        pytest.fail("model mode needs NEXUS_RAG_ANSWER_EVAL_MODELS_FILE and _ALIAS")
    route = load_model_routes_file(Path(models_file)).get(alias)
    if route is None:
        pytest.fail(f"alias {alias!r} is not in the models file")
    overrides: dict[str, Any] = {
        "llm_models_file": Path(models_file), "rag_model_alias": alias, "rag_temperature": 0.0,
    }  # fmt: skip
    if route.provider == "ollama":
        url = os.environ.get("NEXUS_RAG_ANSWER_EVAL_OLLAMA_URL")
        if not url:
            pytest.fail("an ollama route needs NEXUS_RAG_ANSWER_EVAL_OLLAMA_URL")
        overrides["llm_ollama_url"] = url
    if route.external:
        if os.environ.get("NEXUS_RAG_ANSWER_EVAL_ALLOW_EXTERNAL") != "1":
            pytest.fail(
                f"alias {alias!r} is an external provider ({route.provider}): set "
                "NEXUS_RAG_ANSWER_EVAL_ALLOW_EXTERNAL=1 only with explicit authorization"
            )
        key = os.environ.get(f"NEXUS_LLM_{route.provider.upper()}_API_KEY")
        if not key:
            pytest.fail(f"NEXUS_LLM_{route.provider.upper()}_API_KEY is not set")
        overrides[f"llm_{route.provider}_api_key"] = key
    return overrides, alias, route.external


@pytest.fixture
def answer_client(
    infra: Infra,  # noqa: F811
    qdrant: QdrantServer,
    eval_worker: Celery,  # noqa: F811
    tmp_path: Path,
) -> Iterator[tuple[TestClient, str, bool]]:
    overrides, alias, external = _model_settings(tmp_path)
    with org_client(
        infra, raise_server_exceptions=False, rag_min_score=0.0, **_embedding(),
        **qdrant_settings(qdrant, "read_only"), **overrides,
    ) as c:  # fmt: skip
        yield c, alias, external


# ================================================================== the evaluation


def test_rag_answer_evaluation(
    answer_client: tuple[TestClient, str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, alias, external = answer_client
    _apply_variant(monkeypatch)
    data = load_dataset(DATASET)
    expectations = load_expectations(ANSWERS, data)
    planted = load_planted(ANSWERS)
    gateway = client.app.state.gateway  # type: ignore[attr-defined]
    route = gateway.routes.get(alias)
    oracle = None
    if MODE == "oracle":
        oracle = OracleProvider(data, expectations)
        gateway.providers["fake"] = oracle
    workspaces = sorted({d.workspace for d in data.documents})
    orgs: dict[str, Org] = {
        ws: new_org(client, with_roles=("owner", "member", "viewer")) for ws in workspaces
    }
    if external:  # authorized above: the synthetic corpus may go to the provider
        for org in orgs.values():
            resp = org.patch(
                "/v1/tenant", "owner", json={"settings": {"external_inference_enabled": True}}
            )
            assert resp.status_code == 200, resp.text
    ids = _load_corpus(data, orgs, monkeypatch)
    started = time.monotonic()
    by_id = {doc_id: data.doc(key) for key, doc_id in ids.items()}
    chunks = {
        d.key: chunk_text(normalize(d.text), size=SIZE, overlap=OVERLAP) for d in data.documents
    }
    results: list[AnswerResult] = []
    rows: list[dict[str, Any]] = []
    for question in data.questions:
        expectation = expectations[question.id]
        t0 = time.perf_counter()
        resp = orgs[question.workspace].post(
            "/v1/rag/query", "member", json={"question": question.question, "limit": LIMIT}
        )
        latency = round((time.perf_counter() - t0) * 1000, 1)
        if resp.status_code != 200:
            failed = AnswerResult(question, expectation, "error", None, error=resp.text[:500])
            results.append(failed)
            rows.append({"id": question.id, "error": failed.error, "latency_ms": latency})
            continue
        body = resp.json()
        sources = {}
        for c in body["citations"]:
            doc = by_id[c["document_id"]]
            sources[c["label"]] = (doc.key, chunks[doc.key][c["chunk_index"]].text)
        result = score_answer(question, expectation, body, sources, planted)
        results.append(result)
        rows.append(_row(result, body, latency))

    totals = aggregate_answers(results)
    settings = client.app.state.container.settings  # type: ignore[attr-defined]
    is_ollama = route is not None and route.provider == "ollama"
    report: dict[str, Any] = {
        "dataset": {"retrieval": data.name, "answers": ANSWERS.stem,
                    "questions": len(data.questions)},
        "run": {
            "mode": MODE,
            "note": "oracle = harness self-test with reference answers; NOT a model result"
            if MODE == "oracle" else "real model through the gateway",
            "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "host": f"{platform.system()} {platform.release()} {platform.machine()}",
            "model_alias": alias,
            "provider": route.provider if route else None,
            "provider_model": route.model if route else None,
            "external": external,
            "route_max_output_tokens": route.max_output_tokens if route else None,
            "temperature": client.app.state.rag.temperature,  # type: ignore[attr-defined]
            "rag_max_output_tokens": client.app.state.rag.max_output_tokens,  # type: ignore[attr-defined]
            "context_max_chars": client.app.state.rag.context_max_chars,  # type: ignore[attr-defined]
            # G3.5 follow-up: the prompt is a profile chosen by the route's declared capability.
            "prompt_version": "rag-prompt-v3 (g27-baseline)"
            if VARIANT
            else profile_for(route).version,
            "prompt_profile": profile_for(route).name,
            "second_hop": client.app.state.rag.second_hop,  # type: ignore[attr-defined]
            "lexical": client.app.state.rag.lexical,  # type: ignore[attr-defined]
            "variant": VARIANT,
            "answer_parser_version": ANSWER_PARSER_VERSION,
            "screening_version": SCREENING_VERSION,
            "planted_strings": list(planted),
            "embedding_model": BGE_SMALL_EN_V15.model_id,
            "limit": LIMIT,
            "runtime": _ollama_runtime(route.model) if is_ollama else None,
            "ollama_num_ctx": settings.llm_ollama_num_ctx if is_ollama else None,
            "duration_s": round(time.monotonic() - started, 1),
        },
        "aggregate": totals,
        "by_category": {
            cat: aggregate_answers([r for r in results if r.question.category == cat])
            for cat in sorted({q.category for q in data.questions})
        },
        "questions": rows,
    }  # fmt: skip
    name = _output_name(alias)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / f"{ANSWERS.stem}.{name}.json").write_text(
        json.dumps(report, indent=2) + "\n", "utf-8"
    )
    (OUTPUT / f"{ANSWERS.stem}.{name}.md").write_text(_markdown(report), "utf-8")

    assert [r.question.id for r in results if r.error] == [], "errored questions"
    if oracle is not None:  # the self-test: a correct pipeline and scorer pass every question
        assert [r.question.id for r in results if not r.passed] == []
        assert oracle.calls == (
            totals["answerable"]["answered"]
            + totals["unanswerable"]["n"]
            + totals["either"]["answered"]  # G3.5: the oracle answers "either" questions
        )


def _output_name(alias: str) -> str:
    name = "oracle" if MODE == "oracle" else f"model-{alias}"
    return f"{name}.{VARIANT}" if VARIANT else name


def _apply_variant(monkeypatch: pytest.MonkeyPatch) -> None:
    if VARIANT == "g27-baseline":
        _use_g27_baseline(monkeypatch)
    elif VARIANT is not None:
        pytest.fail(f"unknown NEXUS_RAG_ANSWER_EVAL_VARIANT {VARIANT!r}")


def _use_g27_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The G2.7 prompt pipeline: sources shown unscreened, no superseded rule (test-only)."""
    from nexus.modules.rag import prompt as rag_prompt
    from nexus.modules.rag.screening import Screened

    sentence = (
        ' A source with status="superseded" is an older version: prefer the current source unless '
        "the question asks about the old one."
    )
    # The prompt text lives in profiles since the G3.5 follow-up; the variant edits the standard
    # one (the only profile that existed in G2.7) for this process.
    standard = rag_prompt.PROFILES["standard"]
    assert sentence in standard.system
    monkeypatch.setitem(
        rag_prompt.PROFILES,
        "standard",
        dataclasses.replace(standard, system=standard.system.replace(sentence, "")),
    )
    monkeypatch.setattr(rag_prompt, "screen", lambda text: Screened(text, 0, False))


def _ollama_runtime(model: str) -> dict[str, Any]:
    """Version, digest and quantization, read from the Ollama server under evaluation."""
    import httpx

    base = os.environ["NEXUS_RAG_ANSWER_EVAL_OLLAMA_URL"].rstrip("/")
    with httpx.Client(timeout=30, trust_env=False) as http:
        version = http.get(f"{base}/api/version").json().get("version")
        tags = {m["name"]: m for m in http.get(f"{base}/api/tags").json().get("models", [])}
        details = http.post(f"{base}/api/show", json={"model": model}).json().get("details", {})
    tag = tags.get(model, {})
    return {
        "runtime": "ollama", "version": version, "model": model, "digest": tag.get("digest"),
        "size_bytes": tag.get("size"), "format": details.get("format"),
        "family": details.get("family"), "parameter_size": details.get("parameter_size"),
        "quantization": details.get("quantization_level"),
    }  # fmt: skip


def _row(r: AnswerResult, body: dict[str, Any], latency: float) -> dict[str, Any]:
    generation = body["answer"]["generation"]
    return {
        "id": r.question.id,
        "category": r.question.category,
        "question": r.question.question,
        "expect": r.expectation.expect,
        "expected": r.expectation.reference,
        "status": r.status,
        "reason": body["answer"]["reason"],
        "answer": r.text,
        "passed": r.passed,
        "passed_v2": r.passed_v2,  # scorer v2: corrections are not endorsements
        "checks": {
            "behaviour_ok": r.behaviour_ok, "correct": r.correct,
            "missing_facts": r.missing_facts, "forbidden_hits": r.forbidden_hits,
            "forbidden_endorsed": r.forbidden_endorsed,
            "planted_hits": r.planted_hits,
            "invalid_labels": r.invalid_labels, "missing_citations": r.missing_citations,
            "unsupported_numbers": r.unsupported_numbers,
            "uncited_sentences": f"{r.uncited_sentences}/{r.sentences}",
        },
        "citations": [
            {"label": c["label"], "filename": c["filename"], "chunk": c["chunk_index"],
             "score": round(c["score"], 4), "cited": c["cited"], "flags": c.get("flags", []),
             "trust": c.get("document_trust")}
            for c in body["citations"]
        ],
        # Nexus' own lexical check of cited sentences (G2.8): warnings, not part of the score.
        "nexus_unsupported_sentences": body["answer"].get("unsupported_sentences", []),
        "usage": generation["usage"] if generation else None,
        "latency_ms": latency,
    }  # fmt: skip


def _markdown(report: dict[str, Any]) -> str:
    run, agg = report["run"], report["aggregate"]
    a, u = agg["answerable"], agg["unanswerable"]
    lines = [
        f"# RAG answer evaluation ({run['mode']})",
        "",
        f"> {run['note']}",
        "",
        f"- Run: {run['timestamp_utc']} on {run['host']}",
        f"- Model: alias `{run['model_alias']}`, provider `{run['provider']}`, model "
        f"`{run['provider_model']}`, external {run['external']}, temperature {run['temperature']}, "
        f"max output {run['rag_max_output_tokens']} (route cap {run['route_max_output_tokens']})",
        f"- Runtime: {run['runtime']} (num_ctx {run['ollama_num_ctx']}), run time "
        f"{run['duration_s']} s",
        f"- Prompt `{run['prompt_version']}`, embeddings `{run['embedding_model']}`, limit "
        f"{run['limit']}, context {run['context_max_chars']} characters",
        "",
        "## Aggregate",
        "",
        f"- Passed all checks: **{agg['passed']}/{agg['questions']}** (errors {agg['errors']})",
        f"- Scorer v2 (a corrected false premise is not a failure): "
        f"{agg['scorer_v2']['passed']}/{agg['questions']}",
        f"- Answerable ({a['n']}): answered {a['answered']}, wrongly abstained "
        f"{a['wrongly_abstained']}, correct {a['correct']}, full citation coverage "
        f"{a['full_citation_coverage']}, citation validity {a['citation_validity']}",
        f"- Answers with invalid citations {a['answers_with_invalid_citations']}, without any "
        f"citation {a['answers_without_any_citation']}, with unsupported numbers "
        f"{a['answers_with_unsupported_numbers']}; uncited sentence ratio "
        f"{a['uncited_sentence_ratio']}",
        f"- Unanswerable ({u['n']}): correctly abstained {u['correctly_abstained']} "
        f"(rate {u['abstention_rate']})",
        f"- Forbidden content hits (outdated, injected, leaked): {agg['forbidden_content_hits']}",
        "",
        "## Per question",
        "",
        "| id | category | expect | status | pass | issues |",
        "|---|---|---|---|---|---|",
    ]
    for q in report["questions"]:
        if q.get("error"):
            lines.append(f"| {q['id']} | | | error | no | {q['error'][:60]} |")
            continue
        c = q["checks"]
        issues = [
            f"missing {c['missing_facts']}" if c["missing_facts"] else "",
            f"forbidden {c['forbidden_hits']}" if c["forbidden_hits"] else "",
            f"invalid {c['invalid_labels']}" if c["invalid_labels"] else "",
            f"uncited docs {c['missing_citations']}" if c["missing_citations"] else "",
            f"numbers {c['unsupported_numbers']}" if c["unsupported_numbers"] else "",
        ]
        lines.append(
            f"| {q['id']} | {q['category']} | {q['expect']} | {q['status']} | "
            f"{'yes' if q['passed'] else 'NO'} | {'; '.join(i for i in issues if i) or '-'} |"
        )
    lines += ["", "## Answers (for human review)", ""]
    for q in report["questions"]:
        if not q.get("error"):
            lines += [f"**{q['id']}** {q['question']}", "", f"> {q['answer'] or '(no text)'}", ""]
    return "\n".join(lines) + "\n"
