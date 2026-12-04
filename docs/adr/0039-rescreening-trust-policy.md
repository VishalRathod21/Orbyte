# ADR-0039: Re-screening under the approved trust policy

- **Status:** Accepted (G3.5, workstreams A2/A3)
- **Date:** 2026-11-27

## Context
Documents are screened once, at ingestion (ADR-0033), and the trust row was immutable apart from
review decisions. G3.5 improves the screening rules, so documents screened by older rules must be
screened again, and what a newer screening may do to trust had to be decided. The approved policy
(2026-11-27): clean may automatically become flagged; approved stays approved but requires
re-review; flagged is never cleared automatically; reviewer decisions are audited. It was written
down as a 28-row transition matrix before implementation
(`evals/datasets/trust_transition_matrix_v1.json`, frozen copy, SHA-256 `cb2cda12…c990`).

## Decision

1. **Append-only screening history** (`document_screening_history`, migration 0017): one row per
   screening run (ingestion, legacy re-index, re-screen) with version, counts, flagged chunk
   positions (at most 10,000), and the trust level before and after. No role may change or delete
   a row. A re-screen whose version equals the document's latest record is a no-op (no row).
2. **Only stricter, decided in one function** (`documents.rescreen.decide`, one branch per matrix
   row): `clean` + findings → `flagged`; `approved` + findings the approved screening didn't
   contain (more sentences, more chunks, or a different chunk) → `approved` with
   `review_required`; everything else is unchanged and recorded in the history only. Nothing is
   cleared, approved or un-quarantined automatically.
3. **The database enforces the same rule independently.** The trust guard (replaced in 0017) tells
   a re-screen from a review by the transaction context: a review runs as a user (the 0015 policy
   binds the reviewer to that user); a context without a user (a task, or an API key) may only
   apply the two stricter transitions, and only by naming a new re-screen history record of the
   same document whose outcome matches the change (`basis_history_id`, a same-tenant foreign key).
   It may never touch reviewer columns or clear `review_required`. Every review clears
   `review_required`; a new `acknowledge` decision (approved → approved) is allowed only while it is
   set.
4. **The first screening stays immutable.** The trust row's screening columns keep no `UPDATE`
   privilege for any role, exactly as in 0015 (column grants and the trigger, two layers). A stricter
   outcome points at its history record instead; later comparisons ("new findings") use that basis
   record, or the first screening when there is none. A flagged row may therefore show zero
   findings in its first screening when a re-screen flagged it.
5. **The run** (`POST /v1/documents/rescreen`, owners/admins, user sessions only) is one tenant
   task per page of 25 ready documents on the `default` queue (no embedding model), chained by a
   keyset cursor. Per document: a short transaction checks it (live, ready, not already current)
   and reads its chunks; screening runs outside any transaction; a second transaction locks the
   trust row, re-checks, appends history, applies the decision and audits it. No lock is held
   across documents. A document's failure is counted and logged without stopping the run. A run
   started under another screening version stops instead of mixing versions.
6. **API (additive only):** `trust.review_required`, `screened_by: "rescreen"`, the `acknowledge`
   decision and the re-screen endpoint. Retrieval is unchanged: an approved document with
   `review_required` is retrieved like any approved one.
7. **Judge shadow log** (`document_judge_verdicts`, append-only, counts and versions only) is
   created here for the A1 shadow judge, so A1 needs no migration. Nothing reads it to decide
   trust.

## Consequences
* A rules upgrade can tighten trust across a workspace without manual work, and can never loosen it.
* Matrix row T18 says approving a quarantined document needs an owner; the existing rule (since
  G2.10) is owner **or admin** (`tenant:update`). The permission was not changed (not approved);
  the discrepancy is recorded in the G3.5 report.
  **Amended 2026-11-28 (G3.5 follow-up, migration 0018):** T18 is now enforced. The route
  permission is unchanged (`tenant:update`), the service refuses a non-owner with 403
  `owner_approval_required` and an audit record (`document.trust_change_denied`), and the trust
  guard refuses a user update quarantined -> approved unless the acting user has an active
  membership with the system owner role in that workspace. Every other review stays open to
  owners and admins.
* Documents ingested before 0017 have no history and no chunk positions; their first re-screen
  compares counts only and starts their history.
* A context without a user can tighten trust in the database. That is the intended system path;
  API-key requests reach the trust table only through code paths that never do it.
