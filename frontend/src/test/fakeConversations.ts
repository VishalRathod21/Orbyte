/**
 * In-memory model of `/v1/conversations` (Phase 3, ADR-0042), following the backend's rules:
 * user sessions with `chat:use` only, a conversation visible to its creator alone, one answer at
 * a time, and asking streamed as Server-Sent Events (`question`, `delta`…, then `answer` or
 * `error`). The answer itself comes from FakeRag, so scripted RAG outcomes apply here too.
 */
import type { ConversationMessage, ConversationOut, DocumentOut, QueryResponse } from "@/api/types";
import type { Caller, Reply } from "./fakeDocuments";
import type { FakeRag } from "./fakeRag";

interface Stored {
  owner: string;
  tenant: string;
  conversation: ConversationOut;
  messages: ConversationMessage[];
  busy: boolean;
  deleted: boolean;
}

function problem(status: number, code: string): Reply {
  return { status, body: { type: "about:blank", title: "Error", status, detail: "Error", code } };
}

export function sse(name: string, data: unknown): string {
  return `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
}

export class FakeConversations {
  readonly #rag: FakeRag;
  readonly #items = new Map<string, Stored>();
  #counter = 0;
  /** Questions received, in order (for assertions). */
  asked: string[] = [];

  constructor(rag: FakeRag) {
    this.#rag = rag;
  }

  #id(prefix: string): string {
    this.#counter += 1;
    return `${prefix}0000000-0000-4000-8000-${String(this.#counter).padStart(12, "0")}`;
  }

  #now(): string {
    return new Date(Date.UTC(2026, 10, 28, 9, 0, this.#counter)).toISOString();
  }

  #mine(caller: Caller, id: string): Stored | null {
    const found = this.#items.get(id);
    if (
      !found ||
      found.deleted ||
      found.owner !== caller.userId ||
      found.tenant !== caller.tenantId
    )
      return null;
    return found;
  }

  get(id: string): Stored | undefined {
    return this.#items.get(id);
  }

  /** CRUD routes. Returns null for paths this model does not own. */
  handle(
    method: string,
    path: string,
    body: Record<string, unknown>,
    caller: Caller,
  ): Reply | null {
    if (!path.startsWith("/v1/conversations")) return null;
    if (!caller.permissions.includes("chat:use")) return problem(403, "forbidden");
    if (path === "/v1/conversations" && method === "POST") {
      const id = this.#id("a");
      const now = this.#now();
      const title =
        typeof body.title === "string" && body.title.trim()
          ? body.title.trim()
          : "New conversation";
      const conversation = { id, title, created_at: now, updated_at: now };
      this.#items.set(id, {
        owner: caller.userId,
        tenant: caller.tenantId,
        conversation,
        messages: [],
        busy: false,
        deleted: false,
      });
      return { status: 201, body: conversation };
    }
    if (path === "/v1/conversations" && method === "GET") {
      const items = [...this.#items.values()]
        .filter((c) => !c.deleted && c.owner === caller.userId && c.tenant === caller.tenantId)
        .map((c) => c.conversation)
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
      return { status: 200, body: { items, next_cursor: null } };
    }
    const match = /^\/v1\/conversations\/([^/]+)$/.exec(path);
    if (!match?.[1]) return null;
    const stored = this.#mine(caller, match[1]);
    if (!stored) return problem(404, "conversation_not_found");
    if (method === "GET") {
      return { status: 200, body: { ...stored.conversation, messages: stored.messages } };
    }
    if (method === "PATCH" && typeof body.title === "string") {
      stored.conversation = { ...stored.conversation, title: body.title, updated_at: this.#now() };
      return { status: 200, body: stored.conversation };
    }
    if (method === "DELETE") {
      stored.deleted = true;
      return { status: 204 };
    }
    return problem(405, "method_not_allowed");
  }

  /**
   * `POST /v1/conversations/{id}/messages` as an event stream. Returns a problem Reply when the
   * request is refused before anything is stored, otherwise the full SSE body.
   */
  ask(
    id: string,
    body: Record<string, unknown>,
    caller: Caller,
    docs: readonly DocumentOut[],
  ): Reply | { stream: string } | "network" {
    if (!caller.permissions.includes("chat:use")) return problem(403, "forbidden");
    const stored = this.#mine(caller, id);
    if (!stored) return problem(404, "conversation_not_found");
    if (stored.busy) return problem(409, "answer_in_progress");
    const question = typeof body.question === "string" ? body.question : "";
    const outcome = this.#rag.query({ ...body, mode: "answer" }, caller, docs);
    if (outcome === "network") return "network";
    if (outcome.status === 422 || outcome.status === 404 || outcome.status === 403) return outcome;
    this.asked.push(question);
    const asked = this.#message(stored, "user", question);
    if (stored.messages.length === 1 && stored.conversation.title === "New conversation") {
      stored.conversation = { ...stored.conversation, title: question.slice(0, 80) };
    }
    let text = sse("question", asked);
    if (outcome.status >= 400) {
      const code = (outcome.body as { code?: string }).code ?? "provider_error";
      this.#message(stored, "assistant", "", "failed", code);
      return {
        stream:
          text +
          sse("error", {
            status: outcome.status,
            code,
            detail: "Error",
            retry_after: this.#rag.lastRetryAfter,
          }),
      };
    }
    const result = outcome.body as QueryResponse;
    const answerText = result.answer.text ?? "";
    for (const word of answerText.split(" ").filter(Boolean))
      text += sse("delta", { text: `${word} ` });
    const answer = this.#message(
      stored,
      "assistant",
      answerText,
      result.answer.status,
      result.answer.reason ?? null,
    );
    return { stream: text + sse("answer", { question: asked, answer, result }) };
  }

  #message(
    stored: Stored,
    role: "user" | "assistant",
    content: string,
    status: string | null = null,
    reason: string | null = null,
  ): ConversationMessage {
    const message: ConversationMessage = {
      id: this.#id("m"),
      seq: stored.messages.length + 1,
      role,
      content,
      status,
      reason,
      model: role === "assistant" ? "fast" : null,
      citations: [],
      unsupported_sentences: [],
      created_at: this.#now(),
    };
    stored.messages.push(message);
    stored.conversation = { ...stored.conversation, updated_at: message.created_at };
    return message;
  }
}
