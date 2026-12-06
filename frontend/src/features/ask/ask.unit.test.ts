/**
 * Unit tests for the Ask building blocks: the safe answer parser, the centralized state and
 * error mapping, and the in-memory session (submission, Stop, late responses).
 */
import { parseEvent } from "@/api/client";
import { beforeEach, describe, expect, it } from "vitest";
import { ApiClient } from "@/api/client";
import { ApiError } from "@/api/errors";
import type { ModelOut, QueryResponse } from "@/api/types";
import { TokenStore } from "@/auth/tokenStore";
import { FakeBackend, TENANTS } from "@/test/fakeBackend";
import { FAST_MODEL, QUALITY_MODEL } from "@/test/fakeRag";
import { parseAnswer } from "./answerText";
import { AskSession, DEFAULT_OPTIONS, requestBody, turnSummary, type Turn } from "./askSession";
import { titleFrom } from "./askSession";
import {
  answerView,
  errorView,
  flagNote,
  generationLabel,
  modelChoices,
  NOT_GENERATED_TITLE,
  questionProblem,
  splitCitations,
} from "./presentation";

function response(patch: Partial<QueryResponse["answer"]>, cited: string[] = []): QueryResponse {
  const citation = (label: string) => ({
    label,
    document_id: "d0000000-0000-4000-8000-000000000001",
    filename: "policy.md",
    document_url: "/v1/documents/d",
    chunk_id: "c",
    chunk_index: 0,
    char_start: 0,
    char_end: 500,
    excerpt: "x",
    score: 0.8,
    cited: cited.includes(label),
    flags: [],
    document_trust: "clean" as const,
    hop: 1,
    found_by: "semantic" as const,
  });
  return {
    request_id: "req-1",
    answer: {
      status: "answered",
      text: "A [S1].",
      reason: null,
      generation: null,
      unsupported_sentences: [],
      ...patch,
    },
    citations: [citation("S1"), citation("S2")],
    retrieval: { embedding_model: "m", limit: 5, candidates: 4, used: 2 },
  };
}

describe("parseAnswer", () => {
  it("splits paragraphs and turns known labels into citations", () => {
    const blocks = parseAnswer("First fact [S1]. Second [S2][S1].\n\nNew paragraph.", ["S1", "S2"]);
    expect(blocks).toHaveLength(2);
    expect(blocks[0]).toMatchObject({ type: "paragraph" });
    const labels = (blocks[0] as { inlines: Array<{ type: string; label?: string }> }).inlines
      .filter((i) => i.type === "citation")
      .map((i) => i.label);
    expect(labels).toEqual(["S1", "S2", "S1"]);
  });

  it("never invents a source: unknown labels stay plain text", () => {
    const blocks = parseAnswer("Claim [S9] and [S1].", ["S1"]);
    const inlines = (
      blocks[0] as { inlines: Array<{ type: string; text?: string; label?: string }> }
    ).inlines;
    expect(inlines.filter((i) => i.type === "citation").map((i) => i.label)).toEqual(["S1"]);
    expect(inlines[0]).toMatchObject({ type: "text", text: "Claim [S9] and " });
  });

  it("recognises bulleted and numbered lists", () => {
    const blocks = parseAnswer("Rules:\n- one [S1]\n- two\n\n1. first\n2. second", ["S1"]);
    expect(blocks.map((b) => b.type)).toEqual(["paragraph", "list", "list"]);
    expect(blocks[1]).toMatchObject({ ordered: false });
    expect(blocks[2]).toMatchObject({ ordered: true });
    expect((blocks[1] as { items: unknown[] }).items).toHaveLength(2);
  });

  it("keeps HTML and Markdown as inert text", () => {
    const hostile =
      '<img src=x onerror="alert(1)"> <script>steal()</script> [link](javascript:alert(1))';
    const blocks = parseAnswer(hostile, []);
    expect(blocks).toEqual([
      { type: "paragraph", inlines: [{ type: "text", text: hostile, unsupported: false }] },
    ]);
  });

  it("marks the sentences the backend could not support, citations included", () => {
    const blocks = parseAnswer(
      "Supported claim [S1]. Shaky claim [S2]. Another.",
      ["S1", "S2"],
      ["Shaky claim [S2]."],
    );
    const inlines = (
      blocks[0] as { inlines: Array<{ type: string; unsupported: boolean; text?: string }> }
    ).inlines;
    const flagged = inlines.filter((i) => i.unsupported);
    expect(flagged.map((i) => i.type)).toEqual(["text", "citation", "text"]);
    expect(JSON.stringify(inlines.filter((i) => !i.unsupported))).toContain("Supported claim");
  });

  it("returns nothing for an empty answer", () => {
    expect(parseAnswer("  \n ", [])).toEqual([]);
  });
});

describe("answerView covers every backend state", () => {
  it("answered: passages the answer cites are evidence", () => {
    const r = response({}, ["S1"]);
    expect(answerView(r)).toMatchObject({ kind: "answered", sources: "evidence" });
    const split = splitCitations(r);
    expect(split.cited.map((c) => c.label)).toEqual(["S1"]);
    expect(split.others.map((c) => c.label)).toEqual(["S2"]);
  });

  it.each([
    [{ status: "insufficient_evidence", text: "The sources do not say." }, "insufficient_evidence"],
    [{ status: "no_evidence", text: null, reason: "no_relevant_documents" }, "no_evidence"],
    [{ status: "not_generated", text: null, reason: "retrieval_only" }, "sources_only"],
    [{ status: "not_generated", text: null, reason: "no_model_configured" }, "no_model"],
    [{ status: "not_generated", text: null, reason: "external_inference_disabled" }, "local_only"],
  ] as const)("%j is never shown as an answer and has no evidence", (patch, kind) => {
    const r = response(patch as Partial<QueryResponse["answer"]>, ["S1"]);
    const view = answerView(r);
    expect(view.kind).toBe(kind);
    expect(view.title).toBeTruthy();
    expect(view.sources).toBe("retrieved");
    // Even if a citation claims `cited`, nothing is evidence without an answer.
    expect(splitCitations(r).cited).toEqual([]);
    expect(splitCitations(r).others).toHaveLength(2);
  });

  it("no model: says exactly that, and never calls the passages an answer", () => {
    const r = response({ status: "not_generated", text: null, reason: "no_model_configured" }, [
      "S1",
    ]);
    for (const publicDemo of [false, true]) {
      const view = answerView(r, { publicDemo });
      expect(view.title).toBe("Answer not generated — no inference model configured");
      expect(view.title).toBe(NOT_GENERATED_TITLE);
      expect(view.label).toBe("Answer not generated");
      expect(view.sources).toBe("retrieved");
      expect(view.body).toMatch(/excerpts from the documents, not an AI-generated answer/);
      expect(view.body).toMatch(/each with its citation/);
    }
    const demo = answerView(r, { publicDemo: true }).body ?? "";
    expect(demo).toMatch(/This demo is retrieval-only/);
    expect(demo).toMatch(/nothing was sent to a model provider/);
    // A visitor has no operator to ask; an installation's user does.
    expect(demo).not.toMatch(/operator/);
    expect(answerView(r).body).toMatch(/An operator can configure a model route/);
  });
});

describe("errorView covers the backend's error codes", () => {
  const http = (status: number, code?: string, retryAfter?: number) =>
    new ApiError({
      kind: "http",
      status,
      code,
      retryAfter,
      detail: "internal provider text: upstream 10.0.0.9 refused",
    });

  it.each([
    ["quality_models_not_enabled", 403, [], ["ask_default"]],
    ["quality_concurrency_limited", 429, ["retry"], ["retry", "ask_default"]],
    ["quality_quota_exceeded", 429, [], ["ask_default"]],
    ["provider_timeout", 504, ["retry"], ["retry", "ask_default"]],
    ["provider_unreachable", 502, ["retry"], ["retry", "ask_default"]],
    ["provider_not_configured", 503, ["retry"], ["retry", "ask_default"]],
    ["provider_rate_limited", 429, ["retry"], ["retry", "ask_default"]],
    ["provider_error", 502, ["retry"], ["retry"]],
    ["retrieval_failed", 502, ["retry"], ["retry"]],
    ["gateway_saturated", 503, ["retry"], ["retry"]],
    ["vector_store_unavailable", 503, ["retry"], ["retry"]],
    ["embedding_model_unavailable", 503, ["retry"], ["retry"]],
    ["quality_limiter_unavailable", 503, ["retry"], ["retry"]],
    ["retrieval_not_configured", 503, ["retry"], ["retry"]],
    ["model_not_found", 404, ["refresh_models"], ["refresh_models"]],
  ] as const)("%s", (code, status, defaultActions, explicitActions) => {
    const usingDefault = errorView(http(status, code), false);
    const usingExplicit = errorView(http(status, code), true);
    expect(usingDefault.actions).toEqual(defaultActions);
    expect(usingExplicit.actions).toEqual(explicitActions);
    expect(usingDefault.title).toBeTruthy();
    // Server detail never reaches the user.
    expect(usingDefault.title + usingDefault.message).not.toMatch(
      /10\.0\.0\.9|upstream|internal provider/,
    );
  });

  it("covers authentication, permission, validation, network and unknown failures", () => {
    expect(errorView(new ApiError({ kind: "session-ended", status: 401 }), false).actions).toEqual([
      "sign_in",
    ]);
    expect(errorView(http(401), false).actions).toEqual(["sign_in"]);
    expect(errorView(http(403), false)).toMatchObject({
      title: "You don't have access",
      actions: [],
    });
    expect(errorView(http(422), false).actions).toEqual([]);
    expect(errorView(new ApiError({ kind: "network" }), false)).toMatchObject({
      title: "Can't reach Orbyte",
      actions: ["retry"],
    });
    expect(errorView(http(500), false).actions).toEqual(["retry"]);
    expect(errorView(http(500, "something_new"), false).actions).toEqual(["retry"]);
    expect(errorView(new Error("boom"), false).actions).toEqual(["retry"]);
  });

  it("carries Retry-After", () => {
    expect(errorView(http(429, "quality_concurrency_limited", 2), true).retryAfter).toBe(2);
  });
});

describe("questions and models", () => {
  it("validates like the backend: non-empty, at most 2,000 characters, no NUL", () => {
    expect(questionProblem("   \n")).toBe("Enter a question.");
    expect(questionProblem("a".repeat(2000))).toBeNull();
    expect(questionProblem("a".repeat(2001))).toMatch(/at most 2,000/);
    expect(questionProblem("bad\u0000char")).toMatch(/invalid character/);
  });

  it("sends only fields the API accepts; the default model sends no model field", () => {
    expect(requestBody("Q", DEFAULT_OPTIONS)).toEqual({ question: "Q", limit: 5, mode: "answer" });
    expect(requestBody("Q", { model: "quality", sourcesOnly: false, limit: 3 })).toEqual({
      question: "Q",
      limit: 3,
      mode: "answer",
      model: "quality",
    });
    // Sources only never calls a model, so no model is named.
    expect(requestBody("Q", { model: "quality", sourcesOnly: true, limit: 5 })).toEqual({
      question: "Q",
      limit: 5,
      mode: "retrieve",
    });
  });

  it("offers Default first, friendly tier names, and explains unavailable routes", () => {
    const external: ModelOut = { ...FAST_MODEL, model: "cloud", external: true, available: false };
    const choices = modelChoices([QUALITY_MODEL, FAST_MODEL, external]);
    expect(choices[0]).toMatchObject({ alias: null, label: "Default", available: true });
    expect(choices.map((c) => c.label)).toEqual([
      "Default",
      "Fast · fast",
      "Fast · cloud",
      "Quality",
    ]);
    expect(choices.find((c) => c.alias === "quality")).toMatchObject({ available: false });
    expect(choices.find((c) => c.alias === "quality")?.unavailableReason).toMatch(
      /Not enabled for this workspace/,
    );
    expect(choices.find((c) => c.alias === "cloud")?.unavailableReason).toMatch(
      /External models aren't enabled/,
    );
    // Raw provider model ids are never part of a label.
    expect(JSON.stringify(choices)).not.toMatch(/llama3|qwen3/);
  });

  it("labels the generation from what the backend returned", () => {
    const r = response({
      generation: {
        id: "e",
        model: "quality",
        provider: "ollama",
        provider_model: "qwen3:14b",
        external: false,
        finish_reason: "stop",
        usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2, source: "provider_reported" },
        latency_ms: 13_400,
      },
    });
    expect(generationLabel(r, [FAST_MODEL, QUALITY_MODEL])).toBe(
      "Quality (quality) · local · 13.4 s",
    );
    expect(generationLabel(r, undefined)).toBe("quality · local · 13.4 s");
    expect(generationLabel(response({}), [FAST_MODEL])).toBeNull();
  });

  it("explains screening flags in plain words", () => {
    expect(flagNote("instructions_withheld")).toMatch(/withheld from the model/);
    expect(flagNote("superseded")).toMatch(/superseded/);
    expect(flagNote("new_flag")).toContain("new_flag");
  });
});

describe("AskSession", () => {
  let server: FakeBackend;
  let session: AskSession;
  let tokens: TokenStore;

  const settled = async (predicate: (turns: readonly Turn[]) => boolean) => {
    for (let i = 0; i < 400; i += 1) {
      if (predicate(session.getSnapshot())) return session.getSnapshot();
      await new Promise((r) => setTimeout(r, 5));
    }
    throw new Error(`not settled: ${JSON.stringify(session.getSnapshot().map((t) => t.state))}`);
  };
  const idle = (turns: readonly Turn[]) =>
    turns.length > 0 && turns.every((t) => t.state !== "pending");

  beforeEach(async () => {
    server = new FakeBackend();
    server.latencyMs = 2;
    server.documents.seed(TENANTS.a.id, { filename: "policy.md" });
    const res = await server.fetch("/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ email: "u", password: "correct horse battery" }),
    });
    tokens = new TokenStore();
    tokens.set(TokenStore.grantFrom(await res.json(), Date.now())!);
    session = new AskSession(
      new ApiClient({
        fetch: server.fetch,
        tokens,
        refresh: async () => {},
        onUnauthorized: () => {},
      }),
    );
  });

  it("asks one single-turn question and stores the response", async () => {
    expect(session.ask("  When is business class allowed?  ", DEFAULT_OPTIONS)).toBe(1);
    const [turn] = await settled(idle);
    expect(turn).toMatchObject({ state: "done", question: "When is business class allowed?" });
    expect(turn!.response?.answer.status).toBe("answered");
    expect(server.rag.requests).toEqual([
      { question: "When is business class allowed?", limit: 5, mode: "answer" },
    ]);
    expect(turnSummary(turn!)).toBe("Answered · 4.1 s");
  });

  it("never sends earlier turns: each request carries only its own question", async () => {
    session.ask("First question?", DEFAULT_OPTIONS);
    await settled(idle);
    session.ask("Second question?", DEFAULT_OPTIONS);
    await settled((t) => t.length === 2 && idle(t));
    expect(server.rag.requests.map((r) => Object.keys(r).sort())).toEqual([
      ["limit", "mode", "question"],
      ["limit", "mode", "question"],
    ]);
    expect(JSON.stringify(server.rag.requests[1])).not.toContain("First question");
  });

  it("refuses empty questions and a second submit while one is pending", async () => {
    expect(session.ask("   ", DEFAULT_OPTIONS)).toBeNull();
    server.slowPaths = { "/v1/conversations": 60 };
    expect(session.ask("One?", DEFAULT_OPTIONS)).toBe(1);
    expect(session.ask("Two?", DEFAULT_OPTIONS)).toBeNull();
    await settled(idle);
    expect(server.rag.requests).toHaveLength(1);
  });

  it("Stop marks the turn stopped at once and a late response cannot overwrite it", async () => {
    // A transport that ignores abort: the response still arrives after Stop.
    let release: (r: Response) => void = () => {};
    const late = new AskSession(
      new ApiClient({
        fetch: (() => new Promise<Response>((resolve) => (release = resolve))) as typeof fetch,
        tokens,
        refresh: async () => {},
        onUnauthorized: () => {},
      }),
    );
    late.ask("Slow question?", DEFAULT_OPTIONS);
    late.stop();
    expect(late.getSnapshot()[0]).toMatchObject({ state: "stopped", response: null });
    release(
      new Response(JSON.stringify(response({})), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    await new Promise((r) => setTimeout(r, 20));
    expect(late.getSnapshot()[0]).toMatchObject({ state: "stopped", response: null });
    expect(late.pending).toBeNull();
    // A new question is accepted right away.
    expect(late.ask("Next?", DEFAULT_OPTIONS)).toBe(2);
  });

  it("Stop aborts the browser request", async () => {
    server.slowPaths = { "/v1/conversations": 5_000 };
    session.ask("Slow?", DEFAULT_OPTIONS);
    await new Promise((r) => setTimeout(r, 10));
    session.stop();
    const [turn] = await settled(idle);
    expect(turn!.state).toBe("stopped");
    expect(turnSummary(turn!)).toBe("Stopped");
  });

  it("keeps a failed turn with its error and never retries by itself", async () => {
    server.rag.script = [{ error: 504, code: "provider_timeout" }];
    session.ask("Q?", DEFAULT_OPTIONS);
    const [turn] = await settled(idle);
    expect(turn).toMatchObject({ state: "error" });
    expect(turn!.error).toMatchObject({ status: 504, code: "provider_timeout" });
    // Phase 3: answers go through the conversation (one question, one request).
    expect(server.calls.filter((c) => c.endsWith("/messages"))).toHaveLength(1);
    // Retry is explicit and adds a new turn with the same question.
    expect(session.retry(turn!.id)).toBe(2);
    const turns = await settled((t) => t.length === 2 && idle(t));
    expect(turns[1]).toMatchObject({ state: "done", question: "Q?" });
  });

  it("never falls back from Quality by itself; asking with the default is a separate, explicit turn", async () => {
    session.ask("Q?", { model: "quality", sourcesOnly: false, limit: 5 });
    const [turn] = await settled(idle);
    expect(turn!.error).toMatchObject({ status: 403, code: "quality_models_not_enabled" });
    expect(server.rag.requests).toHaveLength(1);
    session.retry(turn!.id, { model: null });
    const turns = await settled((t) => t.length === 2 && idle(t));
    expect(turns[1]!.response?.answer.generation?.model).toBe("fast");
    expect(server.rag.requests[1]).not.toHaveProperty("model");
  });

  it("drops a turn whose answer arrives after the workspace changed", async () => {
    server.slowPaths = { "/v1/conversations": 40 };
    session.ask("Acme question?", DEFAULT_OPTIONS);
    const switched = await server.fetch("/v1/auth/switch-tenant", {
      method: "POST",
      headers: { Authorization: `Bearer ${tokens.get()!.accessToken}` },
      body: JSON.stringify({ tenant_id: TENANTS.b.id }),
    });
    tokens.set(TokenStore.grantFrom(await switched.json(), Date.now())!);
    await new Promise((r) => setTimeout(r, 120));
    expect(session.getSnapshot()).toEqual([]);
  });

  it("clear and dispose forget everything", async () => {
    session.ask("Q?", DEFAULT_OPTIONS);
    await settled(idle);
    session.dispose();
    expect(session.getSnapshot()).toEqual([]);
  });
});

describe("conversations (Phase 3)", () => {
  it("parses Server-Sent Events blocks and ignores comments and junk", () => {
    expect(parseEvent('event: delta\ndata: {"text":"Hi"}')).toEqual({
      name: "delta",
      data: { text: "Hi" },
    });
    expect(parseEvent(": keep-alive")).toBeNull();
    expect(parseEvent("event: delta\ndata: {not json")).toBeNull();
    expect(parseEvent('data: {"a":1}')).toEqual({ name: "message", data: { a: 1 } });
  });

  it("titles a new conversation like the server does", () => {
    expect(titleFrom("  When does   the launch move? ")).toBe("When does the launch move?");
    const long = titleFrom("word ".repeat(40));
    expect(long.length).toBeLessThanOrEqual(80);
    expect(long.endsWith("\u2026")).toBe(true);
  });
});
