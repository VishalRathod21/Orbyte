/**
 * In-memory model of `POST /v1/rag/query` and `GET /v1/llm/models`, following the backend's rules
 * (modules/rag/router.py, rag/service.py, gateway/errors.py): strict request schema, permission
 * checks, model lookup and the Quality opt-in, quarantined documents never retrieved, and the
 * four answer states. Tests can script the next outcomes.
 */
import type { CitationOut, DocumentOut, ModelOut, QueryResponse } from "@/api/types";
import type { Caller, Reply } from "./fakeDocuments";

export type RagStep =
  | { error: number; code?: string; retryAfter?: number }
  | { response: (base: QueryResponse) => QueryResponse }
  | "network";

export const FAST_MODEL: ModelOut = {
  model: "fast",
  provider: "ollama",
  provider_model: "llama3.2:3b",
  external: false,
  max_output_tokens: 1024,
  temperature: true,
  tier: "standard",
  available: true,
};

export const QUALITY_MODEL: ModelOut = {
  model: "quality",
  provider: "ollama",
  provider_model: "qwen3:14b",
  external: false,
  max_output_tokens: 512,
  temperature: true,
  tier: "quality",
  available: false,
};

const ALLOWED_FIELDS = new Set(["question", "limit", "mode", "model"]);

function problem(status: number, code?: string, extra: Record<string, unknown> = {}): Reply {
  return {
    status,
    body: { type: "about:blank", title: "Error", status, detail: "Error", code, ...extra },
  };
}

export class FakeRag {
  models: ModelOut[] = [FAST_MODEL, QUALITY_MODEL];
  /** The server's default answer alias (NEXUS_RAG_MODEL_ALIAS); null = no model configured. */
  defaultModel: string | null = "fast";
  script: RagStep[] = [];
  /** Request bodies received, for assertions. */
  requests: Array<Record<string, unknown>> = [];
  counter = 0;

  /** Retry-After of the last scripted error, read by the fake backend when building headers. */
  lastRetryAfter: number | null = null;

  query(
    body: Record<string, unknown>,
    caller: Caller,
    docs: readonly DocumentOut[],
  ): Reply | "network" {
    this.lastRetryAfter = null;
    const has = (permission: string) => caller.permissions.includes(permission);
    if (!has("documents:read")) return problem(403);
    const mode = body.mode ?? "answer";
    if (mode === "answer" && !has("chat:use")) return problem(403);
    // extra="forbid": tenant ids, document ids or filters can't be supplied.
    const unknown = Object.keys(body).filter((k) => !ALLOWED_FIELDS.has(k));
    const question = typeof body.question === "string" ? body.question : "";
    const limit = body.limit === undefined ? 5 : Number(body.limit);
    if (
      unknown.length > 0 ||
      !question.trim() ||
      question.length > 2000 ||
      !Number.isInteger(limit) ||
      limit < 1 ||
      limit > 10 ||
      !["answer", "retrieve"].includes(String(mode))
    ) {
      return problem(422, undefined, {
        detail: "Request validation failed",
        errors: [{ loc: ["body", unknown[0] ?? "question"], msg: "invalid", type: "value_error" }],
      });
    }
    this.requests.push(body);

    const step = this.script.shift();
    if (step === "network") return "network";
    if (step && "error" in step) {
      this.lastRetryAfter = step.retryAfter ?? null;
      return problem(step.error, step.code);
    }

    const sources = docs
      .filter((d) => d.ingestion?.status === "ready" && d.trust?.level !== "quarantined")
      .slice(0, limit);
    const citations: CitationOut[] = sources.map((doc, index) => ({
      label: `S${index + 1}`,
      document_id: doc.id,
      filename: doc.filename,
      document_url: `/v1/documents/${doc.id}`,
      chunk_id: `c0000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`,
      chunk_index: index,
      char_start: index * 400,
      char_end: index * 400 + 380,
      excerpt: `Excerpt from ${doc.filename}: business class is allowed on flights over six hours.`,
      score: Number((0.9 - index * 0.1).toFixed(2)),
      cited: false,
      flags: doc.trust?.level === "flagged" ? ["instructions_withheld"] : [],
      document_trust: (doc.trust?.level ?? "unscreened") as CitationOut["document_trust"],
      // Always present in the real response (G3.5 B1 and the follow-up).
      hop: 1,
      found_by: "semantic" as const,
    }));
    this.counter += 1;
    const base = (answer: QueryResponse["answer"], cited: string[] = []): QueryResponse => ({
      request_id: `rag-req-${String(this.counter).padStart(4, "0")}`,
      answer,
      citations: citations.map((c) => ({ ...c, cited: cited.includes(c.label) })),
      retrieval: {
        embedding_model: "fake-hash-v1",
        limit,
        candidates: citations.length + 2,
        used: citations.length,
      },
    });
    const none = { text: null, generation: null, unsupported_sentences: [] };

    let result: QueryResponse;
    if (citations.length === 0) {
      result = base({ ...none, status: "no_evidence", reason: "no_relevant_documents" });
    } else if (mode === "retrieve") {
      result = base({ ...none, status: "not_generated", reason: "retrieval_only" });
    } else {
      const alias = typeof body.model === "string" ? body.model : this.defaultModel;
      if (alias === null) {
        result = base({ ...none, status: "not_generated", reason: "no_model_configured" });
      } else {
        const route = this.models.find((m) => m.model === alias);
        if (!route) return problem(404, "model_not_found");
        if (route.external && !route.available) {
          result = base({
            ...none,
            status: "not_generated",
            reason: "external_inference_disabled",
          });
        } else if (route.tier === "quality" && !route.available) {
          return problem(403, "quality_models_not_enabled");
        } else {
          result = base(
            {
              status: "answered",
              text: `Business class is allowed on flights over six hours [S1]. Answered for: ${question}`,
              reason: null,
              generation: {
                id: `e0000000-0000-4000-8000-${String(this.counter).padStart(12, "0")}`,
                model: route.model,
                provider: route.provider,
                provider_model: route.provider_model,
                external: route.external,
                finish_reason: "stop",
                usage: {
                  input_tokens: 120,
                  output_tokens: 20,
                  total_tokens: 140,
                  source: "provider_reported",
                },
                latency_ms: route.tier === "quality" ? 13_400 : 4_100,
              },
              unsupported_sentences: [],
            },
            ["S1"],
          );
        }
      }
    }
    if (step && "response" in step) result = step.response(result);
    return { status: 200, body: result };
  }
}
