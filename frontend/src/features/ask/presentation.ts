/**
 * The single place that turns the RAG API's answer states and error codes into what the Ask page
 * shows. Every state and code here exists in the backend
 * (modules/rag/service.py, modules/rag/errors.py, modules/gateway/errors.py); nothing is invented.
 *
 * Answer states: `answered`, `insufficient_evidence`, `no_evidence` (reason
 * `no_relevant_documents`) and `not_generated` (reasons `retrieval_only`, `no_model_configured`,
 * `external_inference_disabled`). There is no "refusal" state: a model that declines is reported
 * as `insufficient_evidence`.
 */
import { isApiError } from "@/api/errors";
import type { CitationOut, ModelOut, QueryResponse } from "@/api/types";

export const MAX_QUESTION_CHARS = 2000; // MAX_QUERY_CHARS in documents/retrieval.py
export const COUNTER_FROM = 1800;
export const MIN_SOURCES = 1;
export const MAX_SOURCES = 10;
export const DEFAULT_SOURCES = 5;

export type AnswerKind =
  | "answered"
  | "insufficient_evidence"
  | "no_evidence"
  | "sources_only"
  | "no_model"
  | "local_only";

export interface AnswerView {
  kind: AnswerKind;
  /** Short label for lists (Overview, history). */
  label: string;
  /** Shown instead of an answer when there is none. */
  title: string | null;
  body: string | null;
  /**
   * How the returned passages may be described. Only an `answered` response has evidence:
   * passages the answer cites. In every other state the passages were merely retrieved.
   */
  sources: "evidence" | "retrieved";
}

/** The exact wording shown when no model is configured (also the public demo's only state). */
export const NOT_GENERATED_TITLE = "Answer not generated — no inference model configured";

export interface AnswerViewOptions {
  /** The public retrieval-only demo (deploy/cloud-demo): no operator a visitor could ask. */
  publicDemo?: boolean;
}

export function answerView(response: QueryResponse, options: AnswerViewOptions = {}): AnswerView {
  const { status, reason } = response.answer;
  if (status === "answered") {
    return { kind: "answered", label: "Answered", title: null, body: null, sources: "evidence" };
  }
  if (status === "insufficient_evidence") {
    return {
      kind: "insufficient_evidence",
      label: "Not enough evidence",
      title: "The documents don't contain enough to answer this",
      body: "Orbyte found related passages but they don't answer the question, so no answer is shown. Try rephrasing, or check the passages it found.",
      sources: "retrieved",
    };
  }
  if (status === "no_evidence") {
    return {
      kind: "no_evidence",
      label: "No relevant documents",
      title: "No relevant documents found",
      body: "Nothing in this workspace's documents matched the question. Documents that are still processing, or quarantined, are not searched.",
      sources: "retrieved",
    };
  }
  if (reason === "no_model_configured") {
    return {
      kind: "no_model",
      label: "Answer not generated",
      title: NOT_GENERATED_TITLE,
      body: options.publicDemo
        ? "This demo is retrieval-only. Orbyte searched the sample documents and found the passages listed under Sources, each with its citation. They are excerpts from the documents, not an AI-generated answer, and nothing was sent to a model provider."
        : "Orbyte searched the documents and found the passages listed under Sources, each with its citation. They are excerpts from the documents, not an AI-generated answer. An operator can configure a model route to enable answers.",
      sources: "retrieved",
    };
  }
  if (reason === "external_inference_disabled") {
    return {
      kind: "local_only",
      label: "Sources only",
      title: "This workspace only uses local models",
      body: "The selected model runs at an external provider, which this workspace doesn't allow. Nothing was sent. Showing the passages found.",
      sources: "retrieved",
    };
  }
  return {
    kind: "sources_only",
    label: "Sources only",
    title: "Sources only",
    body: "You asked for sources without an answer. These passages matched the question.",
    sources: "retrieved",
  };
}

// ----------------------------------------------------------------------------- errors

export type ErrorAction = "retry" | "ask_default" | "refresh_models" | "sign_in";

export interface ErrorView {
  title: string;
  message: string;
  actions: ErrorAction[];
  /** Seconds to wait before "Try again" (from Retry-After). */
  retryAfter: number | null;
}

const BUSY = "Orbyte is busy or partly unavailable. Try again shortly.";

/** `usedExplicitModel`: the request named a model, so "ask with the default model" makes sense. */
export function errorView(error: unknown, usedExplicitModel: boolean): ErrorView {
  const withDefault = (actions: ErrorAction[]): ErrorAction[] =>
    usedExplicitModel ? [...actions, "ask_default"] : actions;
  const view = (title: string, message: string, actions: ErrorAction[]): ErrorView => ({
    title,
    message,
    actions,
    retryAfter: isApiError(error) ? (error.retryAfter ?? null) : null,
  });
  if (!isApiError(error)) return view("Something went wrong", "Try again.", ["retry"]);
  if (error.kind === "network") {
    return view(
      "Can't reach Orbyte",
      "Check your connection, then try again. Your question is kept.",
      ["retry"],
    );
  }
  if (error.kind === "session-ended" || (error.kind === "http" && error.status === 401)) {
    return view("Your session ended", "Sign in again to continue.", ["sign_in"]);
  }
  switch (error.code) {
    case "quality_models_not_enabled":
      return view(
        "Quality isn't enabled for this workspace",
        "An owner or admin can enable Quality models in the workspace settings. Nothing was answered with another model.",
        withDefault([]),
      );
    case "quality_concurrency_limited":
      return view(
        "A Quality answer is already running",
        "This workspace runs one Quality answer at a time. Try again in a moment.",
        withDefault(["retry"]),
      );
    case "quality_quota_exceeded":
      return view(
        "Today's Quality limit is used up",
        "This workspace has used its Quality answers for today. The limit resets at midnight UTC.",
        withDefault([]),
      );
    case "provider_rate_limited":
      return view(
        "The model provider is rate limiting",
        "Try again shortly.",
        withDefault(["retry"]),
      );
    case "provider_timeout":
      return view(
        "The model took too long to answer",
        "No answer was produced in time.",
        withDefault(["retry"]),
      );
    case "provider_unreachable":
    case "provider_not_configured":
      return view(
        "The model is unavailable",
        "The answer model can't be reached right now.",
        withDefault(["retry"]),
      );
    case "provider_error":
    case "retrieval_failed":
    case "rag_failed":
    case "usage_recording_failed":
      return view(
        "Something went wrong getting an answer",
        "Try again. If it keeps happening, share the reference below with an administrator.",
        ["retry"],
      );
    case "gateway_saturated":
    case "vector_store_unavailable":
    case "embedding_model_unavailable":
    case "embedding_failed":
    case "quality_limiter_unavailable":
    case "retrieval_not_configured":
      return view("Orbyte is busy", BUSY, ["retry"]);
    case "model_not_found":
      return view(
        "That model is no longer available",
        "The model list was refreshed. Choose a model and ask again.",
        ["refresh_models"],
      );
    case "external_inference_not_enabled":
      return view(
        "This workspace only uses local models",
        "The selected model runs at an external provider, which this workspace doesn't allow.",
        withDefault([]),
      );
    default:
      break;
  }
  if (error.status === 403) {
    return view("You don't have access", "Your role can't ask questions in this workspace.", []);
  }
  if (error.status === 422) {
    return view(
      "The question couldn't be accepted",
      "Check the question (1 to 2,000 characters) and try again.",
      [],
    );
  }
  if (error.status === 429) return view("Too many requests", "Try again shortly.", ["retry"]);
  if (error.status === 503) return view("Orbyte is busy", BUSY, ["retry"]);
  return view(
    "Something went wrong getting an answer",
    "Try again. If it keeps happening, share the reference below with an administrator.",
    ["retry"],
  );
}

// ----------------------------------------------------------------------------- question

export function questionProblem(text: string): string | null {
  if (!text.trim()) return "Enter a question.";
  if (text.length > MAX_QUESTION_CHARS)
    return `Use at most ${MAX_QUESTION_CHARS.toLocaleString("en")} characters.`;
  if (text.includes("\u0000")) return "The question contains an invalid character.";
  return null;
}

// ----------------------------------------------------------------------------- models

export interface ModelChoice {
  /** null = no `model` in the request: the server's configured default answers. */
  alias: string | null;
  label: string;
  detail: string;
  available: boolean;
  /** Why it can't be chosen. Derived from the route's tier and locality: the API gives no reason. */
  unavailableReason: string | null;
  quality: boolean;
}

export const DEFAULT_CHOICE: ModelChoice = {
  alias: null,
  label: "Default",
  detail: "The model your administrator set for answers",
  available: true,
  unavailableReason: null,
  quality: false,
};

/** Human-friendly tier name for a route. Raw provider model ids are never shown. */
export function tierLabel(model: Pick<ModelOut, "tier">): string {
  return model.tier === "quality" ? "Quality" : "Fast";
}

export function modelChoices(models: readonly ModelOut[]): ModelChoice[] {
  const perTier = (tier: string) => models.filter((m) => m.tier === tier).length;
  const choices = models.map((model): ModelChoice => {
    const quality = model.tier === "quality";
    const where = model.external ? "External provider" : "Runs locally";
    const reason = model.available
      ? null
      : quality
        ? "Not enabled for this workspace. An owner or admin can enable Quality models in the workspace settings."
        : model.external
          ? "External models aren't enabled for this workspace."
          : "Not available for this workspace.";
    return {
      alias: model.model,
      label: perTier(model.tier) > 1 ? `${tierLabel(model)} · ${model.model}` : tierLabel(model),
      detail: quality ? `Slower, more thorough · ${where}` : where,
      available: model.available,
      unavailableReason: reason,
      quality,
    };
  });
  // Quality last; unavailable after available.
  choices.sort(
    (a, b) => Number(a.quality) - Number(b.quality) || Number(b.available) - Number(a.available),
  );
  return [DEFAULT_CHOICE, ...choices];
}

/** "Fast · local · 4.1 s" from what the backend reports about the generation. */
export function generationLabel(
  response: QueryResponse,
  models: readonly ModelOut[] | undefined,
): string | null {
  const generation = response.answer.generation;
  if (!generation) return null;
  const known = models?.find((m) => m.model === generation.model);
  const name = known ? `${tierLabel(known)} (${generation.model})` : generation.model;
  const seconds = (generation.latency_ms / 1000).toFixed(1);
  return `${name} · ${generation.external ? "external provider" : "local"} · ${seconds} s`;
}

// ----------------------------------------------------------------------------- sources

export const TRUST_NOTE: Record<CitationOut["document_trust"], string | null> = {
  clean: null,
  flagged:
    "This document was flagged at upload for instruction-like text and has not been reviewed.",
  approved: "A reviewer approved this document after it was flagged.",
  unscreened: "This document was added before screening existed and has not been screened.",
};

export function flagNote(flag: string): string {
  if (flag === "instructions_withheld") {
    return "Instruction-like text in this passage was withheld from the model.";
  }
  if (flag === "superseded") return "Marked superseded: a newer statement may replace this one.";
  return `Screening note: ${flag}`;
}

export function splitCitations(response: QueryResponse): {
  cited: CitationOut[];
  others: CitationOut[];
} {
  const evidence = answerView(response).sources === "evidence";
  const cited = evidence ? response.citations.filter((c) => c.cited) : [];
  const others = response.citations.filter((c) => !cited.includes(c));
  return { cited, others };
}
