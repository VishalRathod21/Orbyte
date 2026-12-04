# Nexus: product requirements (G2.14)

**Nexus — your private AI knowledge workspace.** A secure workspace where a team uploads its
internal knowledge, asks questions, and gets answers it can check: every answer shows its evidence,
every document carries a trust status, and the AI runs locally under the workspace's control.

- Status: specification for the frontend milestones G2.15–G2.19.
- Grounded in the implemented backend: [api-contract.md](api-contract.md).
- Related: [personas.md](personas.md), [research-references.md](research-references.md).

## 1. Vision

Teams lose time, and make mistakes, because answers about their own policies, procedures and
decisions are buried in documents. Generic AI chat makes this worse: fluent answers with no
provenance, sent to a third party.

**Nexus makes organizational knowledge answerable and verifiable, without it leaving the
organization.**

It is not a ChatGPT clone. It is a knowledge tool whose answers are always accountable to
documents the team controls.

## 2. Problems

| Problem | Today | Nexus |
|---|---|---|
| "What does our policy actually say?" | Search, open, skim, ask a colleague | Ask in plain language; get a short answer with the exact passages |
| "Can I trust this AI answer?" | No provenance | Every claim cites `[S1]`; the citation opens the document at the passage; unsupported sentences are flagged |
| "Is the source itself trustworthy?" | Anyone can upload anything, including text written to manipulate AI | Every document is screened at upload; flagged documents are visible and reviewable; quarantine removes one from answers |
| "Where does our data go?" | Third-party model providers | Local models by default; external providers only with an explicit, audited workspace opt-in |
| "Who can see and do what?" | Ad-hoc sharing | Workspaces with strict isolation, six roles, an audit log and scoped API keys |

## 3. Users

The full personas are in [personas.md](personas.md).

- **Knowledge worker** (member): asks questions and uploads documents.
- **Workspace admin** (owner, admin): members, trust review, settings and the audit log.
- **Developer / integrator** (developer): API keys; uses the API directly.
- **Reviewer** (viewer, approver): reads and asks, never changes.

## 4. Core use cases (MVP)

1. Sign in (or accept an invitation) and land in the right workspace.
2. Upload policy, procedure and reference documents (`.txt`, `.md`, `.markdown`; UTF-8, at most
   10 MiB each).
3. Watch them process (queued, processing, ready or failed), with the trust status once screened.
4. Ask a question and get an answer with citations. Inspect each citation's excerpt, document,
   trust and screening flags.
5. Handle "not enough evidence" and "no relevant documents" honestly, with a next step.
6. Review flagged documents: approve or quarantine. Re-index after a vector-store problem.
7. Choose the **Quality** model for a hard question, where the workspace has enabled it.
8. Administer: members and invitations, roles, API keys, workspace settings (quality opt-in) and
   the audit log.

## 5. Differentiators

1. **Evidence-first answers.**
   - Citations are mandatory, with exact character spans.
   - "Cited" is kept separate from "also retrieved".
   - Unsupported sentences are flagged.
   - There is no silent general-knowledge fallback.
2. **Document trust:** ingestion-time screening for instruction-like text, four trust levels, and
   a review queue. Trust is shown on every citation.
3. **Controlled model selection:** named tiers (Fast by default; Quality opt-in per workspace,
   limited per workspace). The answering model is always shown, and there is no auto-routing.
4. **Private by default:** local inference (Ollama). The interface states "Local inference" when
   true.
5. **Workspace-grade security:**
   - row-level-security isolation;
   - permission-gated UI backed by server-side enforcement;
   - audit log;
   - one-time secrets for API keys and invitations.

## 6. MVP scope

| Area | In MVP | Backed by |
|---|---|---|
| Auth | Login, signup (when enabled), accept invitation, session refresh and expiry, logout, workspace switch | `/v1/auth/*`, `/v1/invitations/accept`, `/v1/me` |
| Overview | Document counts by status (loaded pages), flagged-review count, recent documents, quick actions, empty state | `/v1/documents` |
| Ask | Single-turn questions, answer states, citations panel, model tier picker, "Sources only" mode, "Ask again with Quality", this-session history (in memory) | `/v1/rag/query`, `/v1/llm/models` |
| Knowledge Base | Upload (multi-file queue, drag and drop), list with status and trust, trust filter, detail panel, index status, retry ingestion, re-index, delete, trust review, workspace re-index | `/v1/documents*` |
| Activity | Audit log with filters (owners and admins) | `/v1/audit-log` |
| Settings | Profile and password; workspace name and quality opt-in; members, roles, invitations; API keys; models (read-only) | `/v1/me*`, `/v1/tenant`, `/v1/members*`, `/v1/roles`, `/v1/invitations*`, `/v1/api-keys*`, `/v1/llm/models` |

## 7. Explicitly not in the MVP

The reason for each is either a missing backend capability (the BD ids in
[api-contract.md](api-contract.md)) or scope discipline.

- **Persistent conversation history and multi-turn chat** (BD-1). The MVP's history lasts one
  session, in memory.
- **Token streaming and server-side stop** (BD-2).
- **Document text preview and full-chunk view** (BD-3). The MVP shows metadata and the 300-character
  excerpts.
- **AI Assistants** (BD-4). Specified as future work; the navigation item is hidden.
- **Self-service password reset** (BD-5); invitation emails (BD-7).
- **Usage and latency dashboards** (BD-10); evaluation results (BD-11); session management (BD-12).
- **Out of scope by design:**
  - visual agent or workflow builders;
  - connectors to SaaS sources;
  - web search;
  - file types beyond text and Markdown;
  - billing;
  - per-message temperature or parameter panels;
  - automatic model routing.

## 8. Success measures (MVP)

- A new user goes from login to first cited answer in under 5 minutes in an empty workspace
  (upload, process, ask).
- Every answer view shows its model and citations. No answer is ever shown without its evidence
  state.
- 100% of permission-gated actions are hidden or disabled for roles that lack the permission, and
  the backend still refuses them (verified by end-to-end tests).
- Accessibility: WCAG 2.2 AA for all MVP screens (keyboard-complete, contrast).

## 9. Expansion (after the MVP)

1. **Conversations and streaming** (BD-1, BD-2): multi-turn, grounded chat with persisted history
   and server-sent events.
2. **Document preview with highlighted citation spans** (BD-3).
3. **Assistants** (BD-4): saved configurations (instructions, document scope, model tier).
4. **Activity:** usage, latency and errors (BD-10); evaluation dashboards (BD-11).
5. **More file types,** each needing an ingestion pipeline: PDF, DOCX.
6. **Collections or document sets** for scoping answers.
