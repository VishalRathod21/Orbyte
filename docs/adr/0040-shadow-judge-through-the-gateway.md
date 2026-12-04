# ADR-0040: The shadow judge runs through the gateway as a task actor

- **Status:** Accepted (G3.5 follow-up, Module 3). This ADR is the security review that
  ADR-0015 requires for a new elevated purpose.
- **Date:** 2026-11-28

## Context
G3.5 added a model-based second opinion on documents (`documents/judge.py`, ADR-0039): a local
model classifies candidate sentences the rules did not flag. On the held-out set, rules plus judge
caught 71 % of injection sentences at a 6.7 % false-positive rate (25 % at document level), which
is useful to measure and too noisy to act on. The judge had no runtime path: the evaluation script
called a local Ollama server directly. How a worker may call a model was left open, because every
gateway call belonged to a user or an API key, and a task has neither.

## Decision
1. **Through the gateway, never around it.** `GatewayService.system_chat(context, command)` is a
   second, much narrower entry point next to `chat`. It reuses the same route table, providers,
   global concurrency limit, per-route deadline, single not-sent retry and required usage record.
2. **A task actor with its own reviewed purpose.** New `SystemPurpose.TASK_SECURITY_SCREENING`
   (`task.security_screening`), bound to `ActorType.TASK`. `system_chat` accepts only a task
   context whose purpose is in `SYSTEM_CHAT_PURPOSES` (today exactly this one). The document
   ingestion purpose cannot call a model.
3. **Local and standard tier only, fail-closed.** `system_chat` refuses any route that is
   `external` or `tier = "quality"`, before anything is sent, **whatever the workspace has opted
   into**. A task never sends workspace content to a third party and never spends a workspace's
   quality quota. No paid provider can be reached on this path.
4. **Attribution in the ledger (migration 0020).** A usage row may have `actor_type = 'task'`, with
   no user, no API key and the purpose in a new `purpose` column. The database refuses a task row
   that is `external`, lacks a purpose or names a user, and admits it only from a context without
   a user, for the context's own tenant.
5. **Off by default; shadow only.** With `NEXUS_JUDGE_MODEL_ALIAS` unset nothing is published. When
   set, a document that becomes ready gets a `judge` task on the `default` queue. The task reads
   the stored chunks, calls the model in batches, and appends **one counts-only row** to
   `document_judge_verdicts`. No code reads that table to decide anything: the judge cannot change
   a document, its trust level, retrieval or an answer.
6. **Failure isolation.** Publishing happens after ingestion has succeeded and never raises. The
   task is never retried and never raises (except for a rejected message): a model error is an
   error count in the verdict; a refused route, a timeout (`NEXUS_JUDGE_TIMEOUT_SECONDS`) or a
   database error records nothing and is logged by type. No answer path waits for it.
7. **No content outside the call.** Logs, the verdict row and the usage row hold counts, versions
   and aliases only. Sentences and the model's reply exist only inside the call.

## Review of the new elevated purpose (ADR-0015 checklist)
| Question | Answer |
|---|---|
| What can a context with this purpose read? | The task's own tenant only (row-level security), like every task context. The task reads one document's state and stored chunks. |
| What can it write? | One append-only verdict row and append-only usage rows. It holds no grant that lets it change `document_trust` to a looser level; the trust guard (0017, 0018) refuses a no-user context any review. |
| Can a principal trigger it? | No. The task has no enqueue permission; only the ingestion task publishes it, for its own tenant. There is no HTTP route. |
| Can it reach an external provider? | No: refused in `system_chat`, and a task usage row with `external = true` is refused by the database. |
| Can document text steer it? | The text is untrusted input to a classifier whose only output is counts. The reply is parsed strictly (`<number>: INJECTION|BENIGN`); anything else is an error count. There are no tools and nothing acts on the result. |
| Cost and load | Local inference only. One document at a time per worker slot, at most 40 candidate sentences (5 calls), bounded output (128 tokens), a wall-clock limit per document, and the gateway's global concurrency limit (a saturated gateway refuses the task rather than queueing it behind users). |

## Consequences
* The judge can now be measured on real workspaces without affecting them. Whether its verdicts
  should ever flag a document is a separate decision that needs its false-positive rate reduced
  first.
* The ingest-worker (which publishes) and the general worker (which runs the task) both need
  `NEXUS_JUDGE_MODEL_ALIAS`; the general worker also needs the routes file, the local model URL
  and network access to the model server (`deploy/compose/judge.override.example.yml`).
* As for API-key rows since 0012, the database can see that no user is acting but not which kind
  of actorless context it is. Which code may open a task context stays the application's boundary.
* Judge calls share the local model with answers. On a small host this adds load after every
  upload; the judge stays off unless an operator turns it on.
* Documents ingested before the judge was enabled are not judged (no backfill task yet).

## Alternatives rejected
* **Direct call to the model server from the worker.** No usage record, no shared limits, and a
  second code path that could later be pointed at an external provider.
* **Reusing `chat` with a synthetic user.** A task would act with a user's authority and the
  ledger would attribute its calls to a person who made none.
* **Letting the judge flag documents.** Not with a 25 % document-level false-positive rate.
