/**
 * The Ask session of one workspace: the open conversation and its turns (Phase 3, ADR-0042).
 *
 * - Answers go through a saved conversation on the server: the first question creates one
 *   (`POST /v1/conversations`), and each question is `POST /v1/conversations/{id}/messages`
 *   streamed as Server-Sent Events. Earlier turns are the server's history for the model.
 * - "Sources only" questions stay a plain `POST /v1/rag/query` (no model, nothing saved).
 * - The browser keeps nothing: no localStorage, sessionStorage, IndexedDB or URL. The server holds
 *   the conversation for its creator only; reopening one loads it from there (`open`).
 * - One request at a time: a second submit while one is pending is refused (the server enforces
 *   the same per conversation).
 * - Stop aborts the request; the server stops the model and stores the answer as "cancelled".
 * - The streamed text is a draft: the final answer (and its status) replaces it.
 * - Never retried automatically: answers cost model time and Quality answers count against a quota.
 */
import type { ApiClient } from "@/api/client";
import { ApiError, isApiError } from "@/api/errors";
import type {
  ConversationDetail,
  ConversationMessage,
  ConversationOut,
  ConversationTurn,
  QueryRequest,
  QueryResponse,
} from "@/api/types";
import { answerView, DEFAULT_SOURCES, questionProblem } from "./presentation";

export interface AskOptions {
  /** A model alias, or null for the server's default (no `model` field is sent). */
  model: string | null;
  sourcesOnly: boolean;
  limit: number;
}

export const DEFAULT_OPTIONS: AskOptions = {
  model: null,
  sourcesOnly: false,
  limit: DEFAULT_SOURCES,
};

export interface AboutDocument {
  id: string;
  filename: string;
}

export type TurnState = "pending" | "done" | "stopped" | "error";

export interface Turn {
  id: number;
  question: string;
  options: AskOptions;
  about: AboutDocument | null;
  state: TurnState;
  startedAt: number;
  /** Time until the response, error or stop, in milliseconds. */
  elapsedMs: number | null;
  response: QueryResponse | null;
  error: unknown;
  /** The answer text streamed so far (a draft, replaced by the final answer). */
  draft: string;
  /** Loaded from a saved conversation: sources carry no excerpts (they are not kept). */
  restored: boolean;
}

export interface OpenConversation {
  id: string;
  title: string;
}

export const MAX_TURNS = 50;

/** One-line outcome of a turn, for lists ("Answered · 4.1 s", "Stopped", "Failed"). */
export function turnSummary(turn: Turn): string {
  if (turn.state === "pending") return "Waiting for the answer…";
  if (turn.state === "stopped") return "Stopped";
  if (turn.state === "error" || !turn.response) return "Failed";
  const label = answerView(turn.response).label;
  const latency = turn.response.answer.generation?.latency_ms;
  return latency === undefined ? label : `${label} · ${(latency / 1000).toFixed(1)} s`;
}

export function requestBody(question: string, options: AskOptions): QueryRequest {
  return {
    question,
    limit: options.limit,
    mode: options.sourcesOnly ? "retrieve" : "answer",
    // No model field at all for the default: the server then uses its configured alias.
    ...(options.model && !options.sourcesOnly ? { model: options.model } : {}),
  };
}

export const NEW_CONVERSATION_TITLE = "New conversation";
const TITLE_CHARS = 80;

/** The server's title rule for a new conversation (conversations/service.py `_title_from`). */
export function titleFrom(question: string): string {
  const words = question.split(/\s+/).filter(Boolean).join(" ");
  if (words.length <= TITLE_CHARS) return words;
  const cut = words.slice(0, TITLE_CHARS - 1);
  const space = cut.lastIndexOf(" ");
  return (space > 0 ? cut.slice(0, space) : cut) + "…";
}

/** A stored assistant message as the response shape the answer view renders. */
export function restoredResponse(answer: ConversationMessage): QueryResponse {
  const status = answer.status;
  const shown =
    status === "answered" ||
    status === "insufficient_evidence" ||
    status === "no_evidence" ||
    status === "not_generated"
      ? status
      : "not_generated";
  return {
    request_id: answer.id,
    answer: {
      status: shown,
      text: answer.content || null,
      reason: (answer.reason as QueryResponse["answer"]["reason"]) ?? null,
      generation: null,
      unsupported_sentences: answer.unsupported_sentences,
    },
    citations: answer.citations.map((c) => ({
      // Milestone 4: a saved answer's source may have been deleted or quarantined since.
      availability: c.availability,
      label: c.label,
      document_id: c.document_id,
      filename: c.filename,
      document_url: c.document_url,
      chunk_id: c.chunk_id,
      chunk_index: c.chunk_index,
      char_start: c.char_start,
      char_end: c.char_end,
      excerpt: "",
      score: c.score,
      cited: c.cited,
      flags: c.flags,
      document_trust: c.document_trust as QueryResponse["citations"][number]["document_trust"],
      hop: c.hop,
      found_by: c.found_by as QueryResponse["citations"][number]["found_by"],
    })),
    retrieval: { embedding_model: "", limit: answer.citations.length, candidates: 0, used: 0 },
  };
}

export class AskSession {
  readonly #api: ApiClient;
  readonly #now: () => number;
  #turns: Turn[] = [];
  #snapshot: readonly Turn[] = [];
  #listeners = new Set<() => void>();
  #controller: AbortController | null = null;
  #nextId = 1;
  #conversation: OpenConversation | null = null;
  #conversationListeners = new Set<() => void>();

  constructor(api: ApiClient, now: () => number = Date.now) {
    this.#api = api;
    this.#now = now;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  };

  getSnapshot = (): readonly Turn[] => this.#snapshot;

  /** The saved conversation the next answer goes to (null: a new one is created). */
  get conversation(): OpenConversation | null {
    return this.#conversation;
  }

  subscribeConversation = (listener: () => void): (() => void) => {
    this.#conversationListeners.add(listener);
    return () => this.#conversationListeners.delete(listener);
  };

  getConversation = (): OpenConversation | null => this.#conversation;

  #setConversation(conversation: OpenConversation | null): void {
    this.#conversation = conversation;
    for (const listener of this.#conversationListeners) listener();
  }

  /** Start over: the next question opens a new conversation. Refused while one is pending. */
  startNew(): boolean {
    if (this.pending) return false;
    this.clear();
    this.#setConversation(null);
    return true;
  }

  /** Load a saved conversation and continue it. Refused while an answer is pending. */
  async open(conversationId: string): Promise<boolean> {
    if (this.pending) return false;
    const detail = await this.#api.get<ConversationDetail>(`/v1/conversations/${conversationId}`);
    if (this.pending) return false;
    const turns: Turn[] = [];
    const messages = detail.messages;
    for (let index = 0; index < messages.length; index += 1) {
      const message = messages[index];
      if (!message || message.role !== "user") continue;
      const next = messages[index + 1];
      const answer = next && next.role === "assistant" ? next : null;
      const failed = !answer || answer.status === "failed" || answer.status === "cancelled";
      turns.push({
        id: this.#nextId++,
        question: message.content,
        options: { ...DEFAULT_OPTIONS },
        about: null,
        state: !answer
          ? "error"
          : answer.status === "cancelled"
            ? "stopped"
            : failed
              ? "error"
              : "done",
        startedAt: Date.parse(message.created_at),
        elapsedMs: answer ? Date.parse(answer.created_at) - Date.parse(message.created_at) : null,
        response: answer && !failed ? restoredResponse(answer) : null,
        error:
          answer?.status === "failed"
            ? new ApiError({
                kind: "http",
                status: 502,
                title: "Error",
                code: answer.reason ?? undefined,
              })
            : null,
        draft: "",
        restored: true,
      });
    }
    this.#controller?.abort();
    this.#turns = turns.slice(-MAX_TURNS);
    this.#setConversation({ id: detail.id, title: detail.title });
    this.#publish();
    return true;
  }

  get pending(): Turn | null {
    return this.#turns.find((t) => t.state === "pending") ?? null;
  }

  /** Returns the new turn's id, or null when refused (invalid question, or one is pending). */
  ask(question: string, options: AskOptions, about: AboutDocument | null = null): number | null {
    const text = question.trim();
    if (this.pending || questionProblem(text)) return null;
    const turn: Turn = {
      id: this.#nextId++,
      question: text,
      options: { ...options },
      about,
      state: "pending",
      startedAt: this.#now(),
      elapsedMs: null,
      response: null,
      error: null,
      draft: "",
      restored: false,
    };
    this.#turns = [...this.#turns, turn].slice(-MAX_TURNS);
    const controller = new AbortController();
    this.#controller = controller;
    this.#publish();
    void this.#run(turn, controller);
    return turn.id;
  }

  /** Stop waiting for the pending answer. */
  stop(): void {
    const turn = this.pending;
    if (!turn) return;
    this.#settle(turn, "stopped", null, null);
    this.#controller?.abort();
  }

  /** Ask a finished turn's question again, optionally with other options. A new turn is added. */
  retry(turnId: number, overrides: Partial<AskOptions> = {}): number | null {
    const turn = this.#turns.find((t) => t.id === turnId);
    if (!turn || turn.state === "pending") return null;
    return this.ask(turn.question, { ...turn.options, ...overrides }, turn.about);
  }

  clear(): void {
    this.#controller?.abort();
    this.#turns = [];
    this.#publish();
  }

  /** Sign-out, workspace change or unmount: abort and forget everything. */
  dispose(): void {
    this.clear();
  }

  async #run(turn: Turn, controller: AbortController): Promise<void> {
    try {
      if (turn.options.sourcesOnly) {
        const response = await this.#api.post<QueryResponse>(
          "/v1/rag/query",
          requestBody(turn.question, turn.options),
          { signal: controller.signal },
        );
        this.#settle(turn, "done", response, null);
        return;
      }
      await this.#converse(turn, controller);
    } catch (error) {
      if (isApiError(error) && error.kind === "aborted") {
        this.#settle(turn, "stopped", null, null);
      } else if (isApiError(error) && error.kind === "stale") {
        // The workspace changed while waiting: this turn belongs to nowhere. Drop it.
        this.#turns = this.#turns.filter((t) => t.id !== turn.id);
        this.#publish();
      } else {
        this.#settle(turn, "error", null, error);
      }
    } finally {
      if (this.#controller === controller) this.#controller = null;
    }
  }

  /** Ask in the open conversation (creating it first), streaming the answer. */
  async #converse(turn: Turn, controller: AbortController): Promise<void> {
    let conversation = this.#conversation;
    if (!conversation) {
      const created = await this.#api.post<ConversationOut>(
        "/v1/conversations",
        {},
        { signal: controller.signal },
      );
      conversation = { id: created.id, title: created.title };
      this.#setConversation(conversation);
    }
    const body = requestBody(turn.question, turn.options);
    let finished = false;
    await this.#api.stream(
      `/v1/conversations/${conversation.id}/messages`,
      {
        question: body.question,
        limit: body.limit,
        ...(body.model ? { model: body.model } : {}),
      },
      (name, data, requestId) => {
        if (name === "delta") {
          const text = (data as { text?: unknown }).text;
          if (typeof text === "string") this.#appendDraft(turn, text);
        } else if (name === "answer") {
          finished = true;
          const result = (data as ConversationTurn).result;
          this.#settle(turn, "done", result, null);
          this.#adoptTitle(conversation, turn.question);
        } else if (name === "error") {
          finished = true;
          const problem = data as {
            status?: number;
            code?: string;
            detail?: string;
            retry_after?: number | null;
          };
          this.#settle(
            turn,
            "error",
            null,
            new ApiError({
              kind: "http",
              status: problem.status ?? 502,
              title: "Error",
              detail: problem.detail,
              code: problem.code,
              retryAfter: problem.retry_after ?? undefined,
              requestId,
            }),
          );
        }
      },
      { signal: controller.signal },
    );
    if (!finished) {
      this.#settle(turn, "error", null, new ApiError({ kind: "network", title: "Network error" }));
    }
  }

  /** The server titles a new conversation after its first question; show the same title. */
  #adoptTitle(conversation: OpenConversation, question: string): void {
    if (this.#conversation?.id !== conversation.id) return;
    if (this.#conversation.title !== NEW_CONVERSATION_TITLE) return;
    this.#setConversation({ id: conversation.id, title: titleFrom(question) });
  }

  #appendDraft(turn: Turn, text: string): void {
    const current = this.#turns.find((t) => t.id === turn.id);
    if (!current || current.state !== "pending") return;
    const updated = { ...current, draft: current.draft + text };
    this.#turns = this.#turns.map((t) => (t.id === turn.id ? updated : t));
    this.#publish();
  }

  /** Only a pending turn can be settled: late responses after Stop are ignored. */
  #settle(turn: Turn, state: TurnState, response: QueryResponse | null, error: unknown): void {
    const current = this.#turns.find((t) => t.id === turn.id);
    if (!current || current.state !== "pending") return;
    const settled: Turn = {
      ...current,
      state,
      response,
      error,
      elapsedMs: this.#now() - current.startedAt,
    };
    this.#turns = this.#turns.map((t) => (t.id === turn.id ? settled : t));
    this.#publish();
  }

  #publish(): void {
    this.#snapshot = this.#turns;
    for (const listener of this.#listeners) listener();
  }
}
