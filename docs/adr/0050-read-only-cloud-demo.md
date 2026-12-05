# ADR-0050: A read-only cloud demo, as a separate hosting profile

- **Status:** Accepted (prepared and rehearsed locally; not deployed)
- **Date:** 2026-12-06

## Context

The workstation that runs the accepted release candidate will not stay available, and the
project has no budget and no payment card. A study of free hosting (2026-12-05) found that the
complete stack cannot run at no cost: there is no free host for the five workers and the
scheduler, and free message and command quotas are too small for their cadence.

What can run is the API alone. That is enough for the central claim of the product: answers
built only from retrieved passages, with citations, and a refusal when the evidence is missing.

Three things stood in the way:

1. **No safe way in for an anonymous visitor.** A shared viewer account would let any visitor
   change its password and would show every visitor's questions to all the others. The database
   deliberately refuses a membership that does not come from an accepted invitation, so a
   "guest" endpoint would have meant a new path through those guards.
2. **Two origins.** A static host plus an API host is two origins; the app has no CORS support
   and uses `SameSite=Strict` cookies and a per-response style nonce.
3. **No superuser.** On a managed PostgreSQL 16 the role that creates a role keeps an `ADMIN`
   membership in it that it cannot revoke. Migration 0029 refuses to run in that state.

## Decision

A separate profile, `deploy/cloud-demo/`, next to the unchanged Compose profiles.

- **The edge is a small worker on the static host** (`pages/_worker.js`). It keeps the `web`
  container's contract: one origin, the same headers, a fresh style nonce per HTML response, the
  visitor's address set and never appended. It passes only an allow-list of API calls.
- **Visitors enter through the product's own invitation flow.** The worker, holding the
  credentials of a demo host account (role admin in the demo workspace only), invites a new
  random address as a viewer, accepts the invitation with a random password it never stores, and
  hands the session cookies to the browser. Each visitor has an own account. No authentication
  code in the backend changed, and no database guard was touched.
- **The API accepts requests only from the edge.** A new, default-off setting, `NEXUS_EDGE_KEY`:
  with it set, every request except `GET /healthz` needs the key, and the key holder names the
  client address. Without the setting nothing changes for existing installations.
- **The schema is migrated where a superuser exists and then transferred.** No migration was
  changed. `bootstrap-managed.sql`, `transfer_schema.py` and `bootstrap-managed-finish.sql`
  create the roles, restore every object under its real owner, compare the result with the source
  statement by statement, and remove the temporary grants.
- **No workers run in the cloud.** Samples are ingested once from a laptop. Visitors cannot
  upload, so nothing queues that nobody would process.
- **External inference only for the public sample workspace**, by the existing per-workspace
  opt-in, and optional: without it, visitors get the retrieved passages. ADR-0044 is unchanged:
  agents never use an external provider, and do not run in this profile at all.

## Consequences

- The demo shows grounded retrieval, citations, trust labels, refusals and conversations. It
  does not show uploads, agents, approvals, evaluations or retention, and says so on the site.
- **A stated deviation in the database:** the provider's account role keeps `ADMIN` on the
  `nexus_*` roles. It is never given to the application. Everything else is verified identical.
- The demo host's password is a secret of the static host. Its reach is the demo workspace,
  which holds only public sample documents.
- Databases, Redis, the vector store and the broker are internet endpoints protected by TLS and
  credentials instead of private networks.
- The worker's allow-list must be kept in step with the API: a new read-only endpoint that
  exposes personal data would need a deny rule. Its tests compare its headers with the nginx
  templates word for word, so those cannot drift silently.
- Schema changes on the managed database need the transfer procedure again.
- Free plans suspend or delete idle services. A demo nobody visits needs a scheduled check.

## Alternatives considered

- **A shared viewer account.** Rejected: one visitor could lock out all others and read their
  questions.
- **A guest sign-in endpoint in the API.** Rejected for now: it needs a new, privileged path
  around the invitation guards in the database, for the benefit of one hosting profile.
- **Relaxing cookies or adding CORS** to avoid a proxy. Rejected: a security regression.
- **Changing migration 0029's check** for managed databases. Rejected: it weakens a deliberate
  safety check for every installation.
- **An in-process queue or synchronous ingestion** to do without workers. Rejected: it would
  silently replace the delivery guarantees the product documents.
- **One free virtual machine with a card on file.** Not chosen by the owner; it also needs ARM64,
  which is unverified.
