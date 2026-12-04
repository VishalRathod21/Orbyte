# ADR-0033: Ingestion-time screening and document trust levels (task G2.10)

- **Status:** Accepted (task G2.10).
- **Date:** 2026-11-26
- **Builds on:** ADR-0025 (ingestion, tenant vectors), ADR-0031 (query-time source screening),
  ADR-0032 (re-index recovery), ADR-0014 (RBAC).

## Context
- **What existed.** G2.8 screened every retrieved chunk at query time. Instruction-like sentences
  were withheld from the prompt, but nothing was recorded about a document itself. A workspace
  could not see which uploads contained injection attempts, nor exclude a hostile document.
- **What was needed.** Screening when a document is ingested, a recorded per-document trust level
  with explicit transitions and reviewers, a defined retrieval behaviour for flagged documents,
  and a guarantee that re-indexing never upgrades trust or skips screening.
- **Constraints.**
  - The original text, canonical chunks, offsets and citations must stay exactly as they are.
  - Tenant isolation and RLS must hold.
  - No new system purpose; no change to migrations 0001–0014.
  - The G2.5–G2.8 evaluation results must not change.

## Decision
1. **One set of rules.** The G2.8 patterns moved from `modules/rag/screening.py` to
   `modules/documents/screening.py`; the RAG module re-exports them. Ingestion and query time run
   identical code. `screen_document(text, chunks)` returns counts only:
   - `instruction_findings`: instruction-like sentences in the whole canonical text;
   - `flagged_chunks`: chunks that contain one;
   - `superseded`: a superseded-version marker is present;
   - `version`: `screen-v1`.
2. **Where it runs.**
   - **Ingestion:** after chunking, off the event loop. The result is recorded **in the same
     transaction that marks the ingestion `ready`**, so no document is ever searchable without a
     screening record. Text, chunks and offsets are never changed.
   - **Re-index** of a document ingested before G2.10 (no record): its canonical text is rebuilt
     from the stored chunks (after the integrity check) and screened; recorded as
     `screened_by = reindex`.
3. **Migration 0015, `document_trust`** (one row per document). It is needed because no existing
   table can hold a changeable decision: `documents` changes only by soft deletion, chunks are
   append-only, and the ingestion record ends at `ready`.
   - **Screening columns are immutable.**
   - **Trust levels and transitions** are enforced by a trigger for every role:

     | Level | Set by | Next |
     |---|---|---|
     | `clean` | ingestion (no findings) | `quarantined` |
     | `flagged` | ingestion (findings > 0) | `approved`, `quarantined` |
     | `approved` | reviewer | `quarantined` |
     | `quarantined` | reviewer | `approved` |

     A row is inserted only as `clean` or `flagged`, consistent with its findings (CHECK
     constraints). **Nothing ever moves to `clean` or `flagged`.** Inserts never overwrite
     (`ON CONFLICT DO NOTHING`), so no retry, redelivery or re-index can change a decision.
   - **Reviews** record the acting user (the RLS `WITH CHECK` binds it to the transaction's user)
     and a database timestamp. They are refused for deleted documents.
   - **Access:** forced RLS, column-level grants (reviews may update only review columns), no
     DELETE or TRUNCATE for any role.
   - A document with no row is `unscreened`.
4. **Retrieval behaviour.**
   - **`quarantined`:** never retrieved or cited. It is excluded from the Qdrant search (so it
     does not take result slots) and, authoritatively, by the PostgreSQL chunk query.
   - **`flagged`, `approved`, `clean`, `unscreened`:** retrievable. Query-time screening applies
     to all of them; **approval never disables screening.** Each citation carries
     `document_trust`, so a flagged, unreviewed source is visible to the reader.
   - The prompt is unchanged (`rag-prompt-v5`).
5. **Reviews and authorization.**
   - `POST /v1/documents/{id}/trust` with `{"decision": "approve" | "quarantine"}` requires
     **`tenant:update`**: owners and admins, user sessions only. API keys can never hold that
     permission, so a leaked key can't approve hostile content or quarantine a workspace.
   - Errors: 404 for missing, foreign or deleted documents; 409 `document_not_screened`; 409
     `trust_transition_not_allowed`.
   - Every decision is audited as `document.trust_changed {previous, new}`.
   - `GET /v1/documents?trust=<level>` is the review queue (`documents:read`). Document responses
     include a `trust` object with counts only.
6. **Observability.** Log events carry counts and levels only, never matched text:
   - `document_screening_flagged`;
   - `trust_level` in `document_ingest_finished` and `document_reindex_finished`;
   - `document_trust_changed`.

## Consequences
- **Visibility and containment.** Injection attempts are visible per document at upload time, and
  a hostile document can be removed from retrieval reversibly, without deleting it.
- **Cost:** about 0.37 ms per 1,200-character chunk, about 1.8% of the embedding time (G2.10
  measurement). Retrieval adds one indexed query for the exclusion list.
- **Pattern-based limits remain:** a false claim written as plain fact is not flagged (ADR-0031
  limitations).
- **Screening changes don't re-screen old documents.** A future change to the rules is recorded
  per document (`screening_version`). Re-screening already-screened documents would need a new
  reviewed path; it is deliberately not part of re-index.
- **Flagged documents are not blocked automatically.** Blocking them would change answers on the
  existing evaluation sets and hide legitimate content that merely quotes an attack; a reviewer
  decides.
- **Bounded exclusion list:** at most 1,000 quarantined documents per workspace go to Qdrant.
  Beyond that, the PostgreSQL filter still excludes them all; results may only be fewer than
  requested.
