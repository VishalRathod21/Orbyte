# Orbyte: technical walkthrough

A guided explanation of how Orbyte works and why it was built this way, for a reader who wants
to understand or discuss the design in depth. Every statement about results points at where it
was measured. Nothing here claims users, uptime or performance that was not observed.

## 1. The one-paragraph version

Orbyte is a multi-tenant retrieval-augmented generation platform. A workspace uploads documents;
they are split, embedded on the CPU by a local model and screened for instruction-like text. A
question is embedded, the workspace's passages are retrieved from a vector store and a full-text
index, and a model writes an answer only from those passages, citing them. If the passages do not
support an answer, Orbyte declines. Agents can run multi-step tasks with tools under human
approval. Everything runs on one machine with Docker Compose and local models by default.

## 2. The request path of a question

1. The browser talks to one origin. A web server (nginx, or a small edge worker in the cloud
   demo) serves the app and forwards `/v1/…` to the API. There is no CORS and no second origin.
2. The API authenticates a short-lived signed access token and opens a database session bound to
   exactly one workspace.
3. The question is embedded in the API process (ONNX model, files verified against pinned
   SHA-256 digests before loading; nothing is downloaded at run time).
4. Retrieval: vector search in Qdrant with a read-only key and a workspace filter, plus lexical
   search in PostgreSQL, merged. Quarantined documents are never retrieved.
5. The model gateway calls the route's model with a deadline, a circuit breaker and a budget.
   Passages are wrapped as untrusted data; the platform's rules sit above any workspace
   instructions.
6. The answer is checked sentence by sentence against the passages. Unsupported sentences are
   reported; with no evidence the answer is a refusal.
7. A usage record is written. If it cannot be written, the answer is withheld: usage is never
   silently lost.

## 3. Decisions worth defending

**Isolation in the database, not only in code.** Every table with workspace data has row-level
security enabled and forced. The application connects as a role that cannot bypass it, and the
role that owns the tables is not the role the API uses. A query that forgets a `WHERE` clause
returns nothing from another workspace. Trade-off: every connection must set its workspace
context, and migrations need care. Evidence: the tenancy, authorization and audit-isolation
tests (more than 250 integration tests).

**A modular monolith.** One codebase and one image with several roles (API, five workers,
scheduler, migration). Module boundaries are enforced by an import linter in CI. Trade-off: one
deployable unit to reason about; no independent scaling of modules, which this project does not
need.

**Queues with at-least-once delivery, made safe by the database.** Workers acknowledge late, so
a killed worker's message is delivered again. Repeats are harmless because the work claims its
target in the database first. An approved tool call is claimed with a compare-and-set before it
is sent, so it is sent once even if two executors overlap. A reconciler re-publishes lost
messages. Evidence: crash and multi-worker tests, including killing a worker in the middle of a
run.

**Separate roles for dangerous work.** Only the retention worker holds the purge credentials.
Definer functions are owned by roles nobody can log in as. A deletion is written to an
independent ledger first, so restoring an old backup deletes again what was deleted.

**Local by default.** Answers come from a local model through Ollama. External providers exist
behind a per-workspace opt-in, and agents never use them (ADR-0044): an agent's working context
can contain anything in the workspace.

**Honest failure.** Rate limiters fail closed. Readiness names the failing dependency. Errors
reach the browser in one format (`application/problem+json`) with a request id.

## 4. Security surface in brief

- Sessions: access token in memory, refresh token in an `HttpOnly`, `Secure`, `SameSite=Strict`
  cookie scoped to `/v1/auth`, rotation on every refresh, signed double-submit CSRF token.
- Content Security Policy without `unsafe-inline` or `unsafe-eval`; one style nonce per HTML
  response for a single library that needs it; scripts get none.
- Six roles with a permission catalogue seeded by migration; a member can never grant a role
  above their own; the database enforces that a membership comes from an accepted invitation.
- Images run as a non-root user with a read-only root file system and no capabilities. CI fails
  on any HIGH or CRITICAL vulnerability that has a fix.
- Known weak spot: prompt-injection screening is rule-based and caught 7 % of independently
  written attacks in the project's own evaluation. The defence that matters is structural:
  passages are data, tools need allow-lists, side effects need approval.

## 5. The read-only cloud demo

The complete stack has no free home: five always-on workers need a machine. What can run for
nothing is the API alone. The interesting part is how little had to change to make that safe
([ADR-0050](../adr/0050-read-only-cloud-demo.md), [deploy/cloud-demo/](../../deploy/cloud-demo/README.md)):

- **Visitors without accounts, with no new authentication code.** The edge worker uses the
  product's own invitation flow: it invites a random address as a viewer and accepts the
  invitation with a password nobody keeps. Each visitor is a separate account, so conversations
  are private and nobody can lock others out. The alternative, a guest endpoint, would have
  needed a privileged path around database guards that exist to stop exactly that.
- **Read-only twice.** The edge passes an allow-list of calls; the API still applies the viewer
  role. Either alone would do; both means a mistake in one is not a breach.
- **The API hidden behind a key.** A default-off setting makes the API refuse every caller
  without the edge's key, and lets the key holder name the visitor's address. That keeps sign-in
  limits per visitor whatever proxies the host adds.
- **A database without a superuser.** PostgreSQL 16 leaves the creator of a role with an `ADMIN`
  grant it cannot remove, and one migration rightly refuses to run in that state. Rather than
  weaken the migration, the schema is migrated where a superuser exists and transferred. The
  first transfer attempt looked fine and was wrong in two ways that only a statement-by-statement
  comparison showed: default privileges had granted the application role extra rights on many functions, and the privileges of
  definer-owned functions had been skipped with a warning. Both are fixed and the comparison is
  now part of the tool.

What it cannot show, and says so: uploads, agents, approvals, evaluations, retention.

## 6. How it was verified

| What | How | Where |
|---|---|---|
| Logic | 2,800+ backend unit tests, 400+ frontend tests | CI, every push |
| Behaviour against real services | 1,306 integration tests on PostgreSQL, Redis, RabbitMQ, Qdrant and an S3 server in containers, as eight isolated shards | CI, every push |
| Images | build, vulnerability gate, start hardened, smoke tests | CI, every push |
| Recovery | killed workers, lost messages, overlapping executors, restore with ledger replay | integration tests and drills |
| The cloud demo | 20 edge tests; a local rehearsal with the API at 0.1 CPU and 512 MB: 44 outside-in checks, 19 refusal, limit and outage checks, 14 browser checks | `deploy/cloud-demo/README.md`, section 7 |

Not verified: any real hosting provider, a public URL, ARM64 hardware, an 8 GB laptop, sustained
load. The cloud demo has never run in a cloud.

## 7. What I would do next, and what I would do differently

- Deploy the demo and replace every "not validated" row with a measurement.
- A stronger injection defence than rules: the evaluation shows the rules are not enough.
- PDF and office formats; an agent editor; citable tool results.
- The integration suite spends about half its time stopping in-process test workers. That is
  the next thing to fix in CI.
- Earlier attention to the hosting constraint. The design assumes one machine with private
  networks; the cloud profile had to recover properties (one origin, private services, a
  superuser) that the single-host design gets for free.

## 8. Questions this design invites

- *Why row-level security instead of a schema per tenant?* One schema keeps migrations and
  pooling simple; forced policies make the isolation independent of application code.
  ([ADR-0002](../adr/0002-multi-tenancy-shared-schema-rls.md))
- *Why not exactly-once delivery?* It does not exist across a broker and a database. At-least-once
  plus idempotent claims gives the property that matters: an action happens once.
- *Why is the demo read-only?* Because ingestion, retention and recovery need workers, and an
  honest reduced demo is better than a complete-looking one whose guarantees silently do not hold.
- *What would break first under load?* The model: one request at a time on the CPU. The API's
  memory was the second limit observed (it peaked just under its 512 MiB limit).
