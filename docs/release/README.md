# Orbyte: release overview (RC1)

Orbyte is a private AI knowledge workspace that you host yourself. A team uploads documents,
asks questions and gets answers that cite the passages they came from; agents can run tasks with
tools, and a person approves anything risky. Each workspace is isolated from every other, and
what happened is recorded in an audit log.

**Status, 2026-12-05.** Release candidate RC1 is accepted with documented limitations as a
**local** release candidate. Every result below comes from one workstation. **Orbyte has not been
deployed on a public host.** Nothing here is a claim of production readiness.

The product was called "Nexus AI" until Milestone 7.3. Commands, settings and image names keep
the `nexus` name on purpose (see [Naming](#naming)).

## What it does

| Area | What you get |
|---|---|
| Workspaces | Any number of isolated workspaces (tenants) on one installation. Isolation is enforced in the database (row-level security on every workspace table), in the vector store and in object storage. |
| People and access | Sign-in with sessions, invitations by link, roles (owner, admin, developer, member, approver, viewer), API keys with a role and an expiry, session and key revocation, an audit log. |
| Knowledge base | Upload plain-text and Markdown documents (up to 10 MiB each; other formats are not supported yet). Documents are split, embedded on the CPU by a local model, screened for instruction-like text, and can be quarantined or re-indexed. |
| Ask | A question is answered only from retrieved passages of the asking workspace, with citations you can open. When the evidence is not there, Orbyte says so instead of guessing. Conversations and streaming answers are supported. |
| Models | A gateway to local models through Ollama (and, if you configure it, external providers), with deadlines, a circuit breaker, budgets and usage records. The public-demo profile uses the local `llama3.2:3b` only. |
| Agents and tools | Agents that answer from documents (`rag_qa`) or use tools from MCP servers (`tool_loop`). A tool marked as needing approval pauses the run until another person approves or rejects it; a call that is not safe to repeat is never sent twice. |
| Evaluation | Datasets, evaluation runs and stored results for answer quality. |
| Retention | Automatic purging on a schedule (deleted documents after 7 days by default), legal holds, user erasure, and a deletion ledger on a separate store so that a restored backup deletes again what was deleted. |
| Operations | One Compose file for production, health and readiness checks, JSON logs, a verified backup tool with 30-day pruning, recovery of lost background work, an operational check script, optional metrics. |

## Live, demo-only, and not available

This is what a visitor of the **public-demo profile** would get. It matters because the demo
profile is deliberately smaller than the full product.

| Feature | Public-demo profile | Workstation profile (large memory) |
|---|---|---|
| Sign in, invitations, roles, API keys, audit log | live | live |
| Upload, ingestion, knowledge base | live | live |
| Ask with citations (`llama3.2:3b`) | live | live |
| Agents that answer from documents (`rag_qa`) | live | live |
| Tool-using agents with **approval and resume** | **not live.** Shown as a clearly labelled, **pre-recorded** demonstration made on a workstation | live (needs `qwen3:14b`, about 13 GiB for the stack) |
| MCP tool servers | none configured | as configured by the operator |
| External model providers | off | off unless the operator configures them |
| Metrics endpoint | off (answers 404) | off unless a token is configured |
| Self sign-up | closed after the first owner | operator's choice |

## How to run it

| You want to | Read |
|---|---|
| Try it on your own machine | The root [README](../../README.md), "Quick start", and [deployment.md](../deployment.md), "Local production-like run" |
| Install it on one AMD64 server | [amd64-runbook.md](../amd64-runbook.md): every step is marked as rehearsed or not |
| Understand the architecture | [deployment.md](../deployment.md), "Architecture"; [IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md); the decision records in [adr/](../adr/) |
| Look up a setting | [configuration.md](../configuration.md) (no secrets appear in any document) |
| Use the API | [api/README.md](../api/README.md) and [api/reference.md](../api/reference.md) |
| Understand security and data handling | [SECURITY.md](SECURITY.md) |
| Back up, restore, set retention | [deploy/backup/README.md](../../deploy/backup/README.md); [operations.md](../operations.md), "Retention and purging" |
| Fix a problem | [deployment.md](../deployment.md), "Troubleshooting"; [amd64-runbook.md](../amd64-runbook.md), section 9 |
| Show a demo | [DEMO.md](DEMO.md) |
| See what changed | [RELEASE_NOTES.md](RELEASE_NOTES.md) |

## Resource needs (public-demo profile, measured on a workstation)

- AMD64 (x86-64), 2 CPU cores for the stack, 12 GB of memory, about 40 GB of disk.
- The whole stack peaked at about 5.4 GiB with two people using it at once.
- Answers take roughly 8 to 25 seconds on two workstation cores. A small server will be slower.

## Known limitations

- **Not deployed publicly.** No public host, public certificate, firewall, outside probe or
  off-machine backup has ever been used with Orbyte. The runbook marks those steps "not
  rehearsed".
- **No approvals on the public demo.** The model that can drive tools does not fit a 12 GB host.
- **One request at a time for the model**, on the CPU. Requests queue behind each other, and a
  large upload holds up other uploads.
- **Watch the API's memory.** An API container that reaches its 512 MiB limit freezes for
  seconds at a time. The known cause is fixed; the runbook and the operational check watch for it.
- **Prompt-injection screening is weak** (rule-based; it caught 7 % of independently written
  attacks). Treat uploaded documents as untrusted.
- **Tool results cannot be cited**, so an answer that rests only on a tool ends as
  "insufficient evidence".
- **No agent editor in the app**: agents are created through the API.
- **Several approvals decided at once** resume one after another, at the speed of the model.
- **Only plain-text and Markdown documents** can be uploaded.
- **No e-mail, no multi-factor sign-in, no single sign-on.** Invitations are links you pass on.
- **One machine, no redundancy.** Monitoring is a script and a manual check until you add a
  probe; the Prometheus and Grafana files are examples that have never been run.
- **ARM64 is unverified**, and the 8 GB laptop profile has not been validated.
- **Four backend texts still say "Nexus"** (the API document's title, two rare tool error
  messages, and the marker "[instruction-like text withheld by Nexus]" that screening writes into
  excerpts). They live in the backend image, which was left byte-identical to the accepted
  release candidate.

## Naming

The product is **Orbyte**. These keep the `nexus` name and must not be renamed without a
migration plan: the Python package and the `nexus` command, `NEXUS_*` settings, database roles
and functions, cookie names, the `nx_live_` API-key prefix, Celery task and queue names, metric
names, storage keys in the browser, Compose service and volume names, and the image names
`nexus-backend` and `nexus-web`. Decision records, evaluation data and earlier reports keep the
old name because they are history.
