# ADR-0042: Saved conversations and streamed answers

- **Status:** Accepted (Phase 3, chat and conversations)
- **Date:** 2026-11-28
- **Resolves:** product gap BD-1 (no conversation persistence) and BD-2 (no server-side cancel)
  from `docs/product/api-contract.md`.

## Context
Questions on the Ask page were independent `POST /v1/rag/query` calls kept only in browser memory:
no history, nothing to reopen, follow-up questions without context, and the whole answer appeared
at once after up to 30 seconds. Stop only stopped the browser from waiting; the model kept going.

## Decision
1. **Storage (migration 0022).** `conversations` (owner = one user of one workspace) and
   `conversation_messages` (append-only). Row-level security limits both to the context's tenant
   **and user**: nobody else sees a conversation, including owners and admins, API keys and tasks.
   Soft deletion is final.
2. **Order and concurrency in the database.** A message's `seq` is assigned by a trigger under the
   conversation's row lock (total, gap-free). One answer at a time per conversation through a
   *turn lease* (`turn_id`, `turn_expires_at`) that only the guard trigger lets a new turn take
   when free or expired; an assistant message can only be written by the turn holding the lease.
   A crashed process blocks a conversation for at most twice the model's deadline plus 60 s.
3. **Same answering, with history.** Each question runs the RAG pipeline of ADR-0027 unchanged
   (retrieval on the current question only, same prompt rules, parsing and validation). Earlier
   answered or declined turns are sent to the model as plain prior messages, newest first within
   6,000 characters and 6 turns; failed and cancelled turns are not history.
4. **What is stored.** Question, answer text, status (the four RAG states plus `failed` and
   `cancelled`), reason, model alias, usage event id, unsupported sentences, and citation
   **metadata** (document and chunk ids, offsets, file name, score, trust, flags). Passage text is
   not stored: a reopened conversation links to the documents, so a deleted or quarantined
   document's text does not live on in conversations.
5. **Streaming.** `POST /v1/conversations/{id}/messages` with `Accept: text/event-stream` sends
   Server-Sent Events: `question`, `delta` (text drafts), then `answer` (stored message and the
   same body as `/v1/rag/query`) or `error` (status, code, detail, retry_after). Errors before
   anything is stored are ordinary HTTP problems. Without the header the endpoint answers once,
   as JSON.
6. **Gateway streaming.** Providers may implement `stream()`; the local Ollama adapter and the
   fake do. External adapters keep non-streaming and send their whole answer as one delta. The
   gateway applies every rule of `chat` (checks, quota, concurrency slot and quality permit held
   for the whole stream, breaker, usage record at the end). A fallback is used only **before the
   first delta**; after text reached the caller, a failure ends the stream with an error.
7. **Cancellation.** A client that disconnects (or presses Stop) closes the response; every layer
   closes its inner stream explicitly (`aclosing`), so the provider connection closes at once and
   Ollama stops generating. The attempt is recorded as `failed`/`cancelled` in the usage ledger
   and the answer as `cancelled` in the conversation; the lease is released.
8. **Access.** User sessions with `chat:use` and `documents:read`. API keys cannot use
   conversations (a conversation belongs to a person); they keep `/v1/rag/query`.

## Consequences
- The Ask page saves every answered question to a conversation the user can reopen; "Sources only"
  stays a plain query and is not saved.
- Streamed text is a draft. The final status can differ (a draft that turns out to be a decline
  ends as `insufficient_evidence`); the UI replaces the draft with the final answer.
- Answers that quote documents are stored server-side for their author. Deleting a document does
  not delete the answer text that quoted it; the citation then points to a document that no
  longer opens.
- Conversations have no retention limit yet (an operator decision; Phase 9).
- The web server must not buffer the event stream; responses carry `X-Accel-Buffering: no`, which
  nginx honours. Its read timeout (`NEXUS_WEB_API_READ_TIMEOUT_SECONDS`) must exceed the longest
  answer.

## Alternatives rejected
- **WebSockets:** a second protocol, auth and proxy path for a one-way stream.
- **Storing excerpts:** convenient for reopening, but it copies document text out of the
  documents' own deletion and quarantine rules.
- **Browser-side history:** answers quote internal documents; nothing is kept in browser storage.
