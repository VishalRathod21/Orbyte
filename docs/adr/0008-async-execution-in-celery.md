# ADR-0008: Running async code in Celery tasks (AsyncRunner)

- **Status:** Accepted (implemented in M0)
- **Date:** 2026-11-21

## Context
All application services are `async` (SQLAlchemy async engine, `redis.asyncio`, aioboto3, and later
async LLM clients). Celery workers execute tasks synchronously. Calling `asyncio.run()` per task
creates and destroys an event loop each time. Loop-bound resources (connection pools, clients) then
cannot be reused, every task reconnects, and objects created on an earlier loop fail with
"attached to a different loop".

## Decision
`nexus.core.async_runner.AsyncRunner`:
- keeps **one long-lived event loop per (process, thread)**;
- detects forks by PID, so a prefork child never touches the parent's loop and creates its own;
  the `threads` pool gets a loop per thread;
- refuses to run inside an already-running loop (that would deadlock), and supports an optional
  timeout;
- runs registered async shutdown callbacks (LIFO) on close, logs failing callbacks without
  aborting the others, then shuts down async generators and the default executor.

On top of it:
- `nexus.tasks.base.async_task(name=...)` registers an `async def` as a Celery task executed on
  the process loop.
- `worker_container()` lazily creates one dependency container (DB engine, Redis, storage) per
  loop and registers its disposal.
- Celery signals close the runner on `worker_process_shutdown` (prefork children) and
  `worker_shutdown` (solo/threads).
- The container's settings come from the Celery app executing the task. This makes it injectable
  in tests, with no global monkeypatching.

## Consequences
- Connection pools are reused across tasks. This is verified by an integration test that runs the
  dependency-check task twice on a real worker against Postgres, Redis and RabbitMQ.
- Unit tests cover: return values, exceptions, loop reuse, a loop-bound resource surviving
  between calls, nested-loop refusal, timeout, fork detection, a loop per thread, LIFO cleanup
  with a failing callback, and async-generator finalization.
- Per-thread loops mean the `threads` pool uses one pool per thread. Prefork (the production
  default in Linux containers) is unaffected. Windows hosts must use `--pool=solo`.

## Alternatives considered
- **`asyncio.run` per task:** rejected (described above).
- **Sync duplicates of every service:** rejected (two code paths).
- **A different task framework with native asyncio:** rejected for now. Celery's maturity,
  routing, retries and RabbitMQ integration outweigh it.
