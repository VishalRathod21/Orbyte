# Background tasks (Celery)

Celery runs on RabbitMQ (broker) with Redis as the result backend. Processes: `nexus worker`
(any number) and `nexus beat` (**exactly one**). Messages are JSON only, acknowledged *after*
execution (`acks_late`) and redelivered if a worker dies. Every queue has a dead-letter queue
(`dlq.<queue>`) for inspection. Design: plan §2.3 and §3.1, ADR-0018.

## Tenant tasks
Any task that touches tenant data must be a **tenant task**:

```python
from nexus.core.tenancy import SystemPurpose
from nexus.tasks.tenancy import TenantTaskContext, tenant_task

@tenant_task(
    name="nexus.tenant.example",               # must start with "nexus.tenant."
    purpose=SystemPurpose.TASK_TENANT_DIAGNOSTIC,  # a reviewed *task* purpose
    enqueue_permission="tenant:read",           # what an enqueuing principal needs (or None)
)
async def example(ctx: TenantTaskContext, *, document_id: str) -> dict:
    async with ctx.transaction() as session:   # tenant-scoped; the tenant is re-checked first
        ...
    return {"ok": True}
```

Enqueue it **after your transaction commits**, from a server-resolved principal:

```python
from nexus.tasks.tenancy import enqueue_tenant_task
enqueue_tenant_task(example, principal, document_id=str(doc_id), idempotency_key=f"doc:{doc_id}")
```

What the framework guarantees:
- **The tenant comes from the principal**, never from the caller. The payload can't contain
  `tenant_id`, `user_id`, `purpose`, `actor_*`, `session_id`, `role` or `permissions`.
- **The enqueuing principal must hold `enqueue_permission`.** API keys need the task to opt in
  (`allow_api_key=True`), and `enqueue_permission=None` means no principal can enqueue it.
- **At execution, nothing in the message is trusted:**
  1. keyword arguments only, and a canonical, non-nil tenant UUID, both checked before any
     database access;
  2. the tenant must exist and be active;
  3. only then the payload.
- **Every `ctx.transaction()`** runs as `TenantContext(tenant, actor_type=TASK, purpose)`. It
  never has a user identity, RLS limits it to the tenant, and the database refuses it any
  membership, role or invitation change.
- **No leftover state:** context is transaction-local, so a failed or retried task leaves nothing
  behind for the next task on the same pooled connection (tested with a one-connection pool).

New task purposes are a **security review** item: add them to `SystemPurpose` and
`PURPOSE_ACTORS` with an ADR. A unit test pins the set.

## Failures and retries
| Class | Examples | What happens |
|---|---|---|
| Rejection | missing or malformed tenant id, unknown or suspended tenant, reserved payload key, positional arguments, bad idempotency key | Dead-lettered, **never retried**. Audited as `task.rejected` (in the tenant if it exists, otherwise tenant-less). |
| Transient | lost database or Redis connection, `raise TransientTaskError(...)` | Retried with exponential backoff (`retry_backoff_seconds * 2**attempt`) up to `max_retries` (default 3). Every attempt re-validates everything. |
| Other | bugs, constraint violations | The task fails and its transaction rolls back. Acknowledged, not redelivered. |

## Idempotency
Delivery is **at least once**, so **task bodies must be idempotent**: check state before acting,
use upserts keyed by natural ids, and lock per entity.

With an `idempotency_key` (pattern `[A-Za-z0-9._:-]{1,128}`):
- **Lock:** a per-tenant Redis lock prevents concurrent duplicates. A duplicate arriving while
  the first runs retries later.
- **Completion marker:** a later duplicate returns the recorded result (default 24 h) without
  running the body.
- **Redis down:** treated as transient. The task retries; it never runs unguarded.

**Known window:** if a worker crashes after the body's transaction commits but before the
completion marker is written, the redelivered message runs the body again. That's why bodies
must stay idempotent even with a key.

### Leased locks (F1 fix): crash recovery
A task registered with `leased=True` (agent runs, approval resumes, evaluations) holds its lock
as a **lease** instead of a fixed TTL.

- **Renewal:** the lock is taken with a TTL of `NEXUS_TASK_LOCK_LEASE_SECONDS` (default 60). While
  the body runs, the owner extends it every lease/4, but only while the key still holds its own
  token (compare-and-extend).
- **A crashed worker** stops renewing, so its lock expires within one lease. RabbitMQ redelivers
  the unacknowledged message. That delivery finds the lock busy and retries after the lock's
  remaining TTL plus 1 s (`LockBusy`, at most lease + 1 s apart), then takes the lock. The body
  resumes the existing work: an agent run from its checkpoint, an evaluation at its first
  unscored case.
- **Waiting has its own budget:** `ceil(lock_ttl_seconds / lease) + 1` lock waits, counted
  separately from transient-error retries (2026-11-29 overnight audit). The count travels in the
  retried message's `nexus_lock_waits` header, together with the trace id. Transient errors
  (lost database or Redis connections, `TransientTaskError`) keep their full `max_retries`
  however many waits came first, and `ctx.attempt` counts transient attempts only. Both budgets
  are bounded: a delivery behind a holder that never releases fails with `LockBusy` after its
  waits. `lock_ttl_seconds` therefore means the longest a delivery may legitimately hold the lock
  (1,200 s for agents, 7,200 s for evaluations, 900 s for ingestion steps), not the key's TTL.
- **A live owner's lock is never taken:** contenders only use `SET NX`. Nothing deletes or
  overwrites another token.
- **Fencing:** an owner that cannot renew for lease/2 (its token is gone, or Redis is
  unreachable) cancels its own body before the key can expire (`LeaseLost`, then retried like any
  transient error). So two deliveries do not execute at the same time.
- **Side effects across a recovery:** an approved tool call is marked executed in the database
  before it is sent, so a recovered delivery reports `already_executed` instead of sending it
  again. Evaluation results are unique per run and case.

Before this fix, the redelivery gave up after about 14 s while the dead worker's fixed-TTL lock
was still held, and the run stayed `running` until someone cancelled it. The two keyed steps
of large-document ingestion (`documents.index_range`, `documents.screen_large`) are leased too
since the overnight audit, where the same defect was reproduced (the document stayed
`processing` until a person retried it after 15 minutes).

**Frozen workers (measured, overnight audit).** If a worker's event loop is blocked for longer
than the lease, it cannot renew; a replacement can take the lock and run while the frozen one is
still inside the same step. The lock cannot prevent that. Side effects are protected in the
database instead:
- an approved tool call is claimed with a compare-and-set (`executed` from false to true,
  `RETURNING`), so exactly one executor sends it;
- evaluation results are `ON CONFLICT (run_id, case_id) DO NOTHING`;
- ingestion ranges only act when the checkpoint equals their start, and upsert deterministic
  point ids;
- an executor's run events are appended only while the run is `running`, checked under the run
  row's lock. An executor that was overtaken stops at its next event (`agent_run_superseded`),
  so nothing is written after `finished` (MW-1, 2026-11-29);
- an executor ends a run only with a conditional `UPDATE … WHERE status = 'running'`, and a
  heartbeat that finds the run not running stops it. So an overtaken executor can never cancel
  or finish a run that another executor paused for approval (MW-2, 2026-11-29).

What is NOT protected: read-only tool calls and model calls may run twice.

## Lost-message recovery (Milestone 5)
A database task whose message was lost (publish failed after the commit, the broker lost it, a
redelivery was acknowledged after a permanent failure) is recovered by the **task reconciler**
(`nexus.system.recover_tasks`, a scheduled job on the general worker, every
`NEXUS_TASK_RECOVERY_INTERVAL_SECONDS`). Full design: docs/reports/milestone-5/README.md.

- **What it recovers:** agent runs `queued`, or `running` without a heartbeat (including a lost
  approval resume: the decision already moved the run to `running`); evaluation runs `queued`, or
  `running` without a scored case; ingestions `pending`, or `processing` without progress.
  Thresholds: `NEXUS_TASK_RECOVERY_*_SECONDS`.
- **How:** a platform-context scan (migration 0029; ids and states only) finds candidates; each
  is decided in its own workspace transaction (domain row locked, state re-checked, recovery row
  claimed: concurrent reconcilers act once), then re-published **after the commit** through the
  original task, routing and **idempotency key**, so it shares the leased lock with any late
  original. Re-publication clears only that key's `done` marker (the database says the work is
  unfinished). A stale evaluation is re-published through `nexus.tenant.evals.recover`, which
  publishes exactly the batch holding the first unscored case; a recovered ingestion carries
  `expect_attempts`, so it runs only the attempt the reconciler meant.
- **Bounded:** at most `NEXUS_TASK_RECOVERY_BATCH` per pass; a target queue with ready messages
  or no consumer defers (not counted); counted attempts back off (doubling, capped) and end, after
  `NEXUS_TASK_RECOVERY_MAX_ATTEMPTS`, in a terminal outcome with an event and audit record
  (`task.recovery_exhausted`): runs `cancelled` / `failed`, evaluations `cancelled` / `failed`,
  ingestions `failed` (retryable by the user), all `recovery_exhausted`.
- **Tool calls (M2.2) are untouched:** the reconciler never sends a call. A recovered run resumes
  under the runner's rules (a claimed call is never re-sent unless idempotent with intact
  arguments); an exhausted run records a claimed call without an outcome as `unknown`.
- **Record:** `task_recovery` (one row per target and stranded state: attempts, backoff, last
  outcome, terminal or resolved time), audit `task.recovery_republished` /
  `task.recovery_exhausted`, logs `task_recovery_*`.

## Durable schedule (Milestone 5)
Beat publishes only `nexus.system.scheduler_tick` (every `NEXUS_SCHEDULER_TICK_SECONDS`). The
tick claims due jobs from `scheduled_jobs` (one active run per job, enforced by a unique index;
`FOR UPDATE SKIP LOCKED`), publishes each with its `schedule_run_id`, and records it in
`scheduled_job_runs` (`claimed -> published -> running -> succeeded | failed`; `lost` when never
started within `NEXUS_SCHEDULER_DISPATCH_LEASE_SECONDS`, `abandoned` past the job's maximum
runtime). After downtime a job runs once; the missed intervals are counted (`missed_runs`). A
job task first marks its run `running`: a duplicate or late message does nothing. Jobs:
`retention-sweep`, `retention-ledger-flush`, `task-recovery`. `nexus schedule status` shows them.
Two beats only double the ticks; each due job is still claimed once.

## Operational notes
- **RabbitMQ publishers are a trust boundary.** The database prevents cross-tenant effects, but
  anyone who can publish can make a valid tenant's task run. Restrict broker credentials to
  Nexus processes.
- **Publishing blocks briefly:** `enqueue_tenant_task` publishes synchronously, after the commit.
  A publish that fails, or a message the broker loses, is recovered by the task reconciler
  (Milestone 5, below).
- **Inspect, don't consume:** look in `dlq.*` with the RabbitMQ UI. Never point a worker at a
  dead-letter queue: it would re-run poison messages.
- **Agent runs (Phase 5, ADR-0044):** `nexus.tenant.agents.run` on the `agents` queue, consumed
  only by the agent-worker, under `task.agent_run`. Its idempotency key is `run:<id>` with a
  leased lock (see above; up to 1,200 s of waiting for a live holder), and the run's own state
  machine makes a redelivery resume or skip, never run twice.
- **Approval resumes (Milestone 2; own worker pool since Milestone 2.1):**
  `nexus.tenant.agents.resume` has its own queue, `agents_priority`, consumed only by the
  **agent-resume-worker** (`--queues=agents_priority --pool=threads --concurrency=1`): the same
  image, runtime, settings, model and MCP access as the agent-worker, which now consumes only
  `agents`. No worker consumes both queues (`nexus worker` refuses that shape), so nothing
  depends on RabbitMQ's prefetch semantics across queues or its deprecated global QoS. Retries
  and lock waits re-publish to the same queue. Authorization, the `resume:<approval>` key,
  leases, fencing, the done marker, MW-1 and MW-2 are unchanged: only the worker differs.
  - **What it guarantees:** a resume never waits behind new runs or evaluations; it waits only
    for resumes ahead of it on the resume pool (one at a time per replica). New runs and
    evaluations keep the agent-workers' full capacity. Measured on the real pilot stack
    (docs/reports/milestone-2.1): a resume behind a backlog started 0.02–0.28 s after the
    approval and no queued run or evaluation started before it (Milestone 2: 6.4–15.1 s, and
    it overtook a queued run in 1 of 4); a second simultaneous resume waited 1.1 s for the
    first; two 30-case evaluations took 299 s while six resumes ran (311 s without resumes).
  - **Capacity:** one replica runs one resume at a time; simultaneous resumes are served in
    order (a resume runs the rest of its run: seconds to minutes). Scale with
    `--scale agent-resume-worker=N`. Each replica loads the embedding model like an
    agent-worker (same 768 MiB limit).
  - **Crash:** a killed resume worker's message is requeued and redelivered to a resume worker
    (never to an agent-worker), which waits for the dead holder's lease
    (`NEXUS_TASK_LOCK_LEASE_SECONDS`) and continues from the checkpoint. With a single replica
    the resume waits until the container is back; run two replicas where that matters.
  - **Rollout (from Milestone 2):** start the agent-resume-worker first (it declares the
    queues and drains `agents_priority`), then switch the agent-workers to `--queues=agents`.
    During the switch both consume `agents_priority`, which is harmless.
  - **Rollback:** to Milestone 2: agent-workers back on `--queues=agents_priority,agents` with
    the Milestone 2 image, then stop the agent-resume-worker. Never delete `agents_priority`
    while it holds messages.
  - **Monitoring:** `nexus_queue_messages_ready{queue="agents_priority"}` should stay near 0
    (the existing `NexusQueueBacklog` alert covers it). In RabbitMQ the queue's consumer count
    must equal the number of agent-resume-worker replicas; 0 means resumes wait.
  - **Failure behaviour:** no agent-resume-worker: resumes wait in the queue (approvals still
    succeed); route deployed before the queue exists: the publish fails
    (`task_create_missing_queues=False`) and the approval answers `approval_resume_failed`, as
    when the broker is down; a poison message goes to `dlq.agents_priority`.
- **Evaluations (Phase 8, ADR-0047; batches since Milestone 2):** `nexus.tenant.evals.run` on
  the `agents` queue (it embeds queries), under `task.evaluation`. It starts the run and scores
  the first batch; each batch then publishes the next as `nexus.tenant.evals.batch` (no
  principal can publish it) with the key `eval:<run>:<start>`, to the tail of `agents`, so queued
  agent runs are served between batches.
  - **Batch size:** `NEXUS_EVAL_BATCH_CASES` (default 10, 1–25), lowered for slow model routes
    so a batch of model timeouts still fits 20 minutes (RabbitMQ's `consumer_timeout` is 30). A
    run keeps the size its first batch chose (it travels in each batch's message).
  - **Exactly once:** a batch is the cases at positions `start .. start + size - 1`, fixed for
    the run, so a redelivered or duplicated batch covers the same cases and publishes the same
    successor (same key: it runs once). Result rows are the durable progress (`UNIQUE (run_id,
    case_id)`); scored cases are skipped. A crash loses at most the case in progress; the
    redelivery waits for the lease (`tenant_task_lock_busy`), then continues.
  - **Bounded queue use:** one chain per run, at most one successor per batch, published only
    after the batch's own cases are scored; plus the existing limit of one active evaluation per
    workspace.
  - **Cancellation** is checked before every case: the next batch of a cancelled run does
    nothing. **Failure:** a batch whose retries are exhausted, that fails with a non-transient
    error, or whose successor cannot be published ends the run `failed`
    (`evaluation_batch_failed`, `evaluation_continue_failed`) instead of leaving it `running`.
  - **Differences from the ingestion range chain:** no checkpoint column or attempt counter (the
    result rows are the checkpoint; a run is never retried in place), and the successor goes to
    the same queue rather than a bulk queue.
  - **Upgrade:** the first batch's lock keeps the 2 h lifetime of the single-delivery design, so
    a message redelivered during an upgrade keeps waiting for an old worker still scoring a whole
    run. Replace all agent-workers together: an old worker does not know `evals.batch` and would
    drop it (the run would stay `running` until cancelled).
- **Broker heartbeat (unchanged: 60 s, RabbitMQ's default; Celery proposes 120 s and the lower value is negotiated).** A frozen worker (paused VM, stopped
  process) is noticed by RabbitMQ after about 2.5 heartbeat intervals: measured 146–161 s at 60 s.
  An isolated experiment (Milestone 1, docs/reports/mw2-reliability-closure, section 9) gave the
  agent-workers only a 30 s heartbeat through a test-only image: frozen workers were detected in
  58–73 s, with no false disconnects while idle (5 min) or busy (8 min, 132 runs), and pauses of
  20 s and 40 s did not disconnect. **Not adopted yet:** it still needs a test on the laptop
  (sleep, CPU contention) and a long soak. No configuration or `.env` change has been made.
- **Smoke test:** `nexus.tenant.diagnostic` (read-only) exercises API → broker → worker → RLS
  end to end.
