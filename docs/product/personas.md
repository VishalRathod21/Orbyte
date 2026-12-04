# Personas (G2.14)

The personas map onto the backend's seeded roles; permissions are listed in
[api-contract.md](api-contract.md#permissions-seeded-system-roles-migration-0003). Names are
illustrative.

## 1. Priya: knowledge worker (role `member`)

- **Context.** An operations specialist. She answers colleagues' questions about travel, expense
  and security policies several times a day.
- **Goals:**
  - a correct answer quickly;
  - a link to the exact paragraph to paste into a reply;
  - confidence that the rule is current, not a superseded version.
- **Frustrations:** search returns whole documents; AI tools sound confident but can't show where
  an answer came from.
- **Uses:**
  - Ask (main surface);
  - upload in Knowledge Base;
  - the citation panel ("Cited in answer" and "Also retrieved"; superseded flags).
- **Can't:** review trust, manage members or see the audit log.
- **Design implications:**
  - Ask must be one keystroke away (`/` focuses the question).
  - Citations must be scannable, showing filename, excerpt and flags.
  - "Not enough evidence" must say what to do next.

## 2. Daniel: workspace admin (role `owner` or `admin`)

- **Context.** IT lead for a 40-person company. He set up Nexus, invites people and is accountable
  for what the AI says.
- **Goals:**
  - keep hostile or wrong documents out of answers;
  - control who can do what;
  - keep data on-premises;
  - decide whether the slow Quality model is worth enabling.
- **Frustrations:** opaque admin tools; no audit trail; AI features that silently send data to
  third parties.
- **Uses:**
  - the trust review queue;
  - workspace re-index;
  - members and invitations;
  - the quality opt-in;
  - the audit log;
  - API key oversight.
- **Design implications:**
  - Admin actions are explicit, confirmed, and show their consequence ("Quarantined documents are
    excluded from answers immediately").
  - The audit log is filterable by action, actor, outcome and date.

## 3. Mei: developer / integrator (role `developer`)

- **Context.** She builds an internal Slack bot that answers from Nexus.
- **Goals:** create a scoped API key; know the endpoints and error codes; see which model answered.
- **Uses:**
  - API keys (create, copy once, revoke);
  - Settings, Models (read-only list with tiers and availability);
  - Ask, to try questions before automating them.
- **Can't:** change workspace settings (`tenant:update`) or approve documents.
- **Design implications:**
  - Show the key secret exactly once, with copy and an "I've stored it" confirmation.
  - Show the request id on errors.

## 4. Alex: reviewer (role `viewer`, or `approver` for future approvals)

- **Context.** A compliance officer who checks what Nexus answers but must not change content.
- **Goals:** ask questions and read documents' metadata and trust status.
- **Uses:** Ask (default model only: viewers have `chat:use` but not `gateway:use`, so there is no
  model picker); Knowledge Base, read-only.
- **Design implications:** no upload, delete, re-index or review controls at all. Disabled or
  absent actions are explained only where they would otherwise confuse ("View only").

## Persona-to-feature matrix

| Feature | Priya (member) | Daniel (owner/admin) | Mei (developer) | Alex (viewer) |
|---|:-:|:-:|:-:|:-:|
| Ask; read citations | ✓ | ✓ | ✓ | ✓ |
| Choose model tier | ✓ | ✓ | ✓ | – (default only) |
| Upload, delete, retry, re-index a document | ✓ | ✓ | ✓ | – |
| Review trust; re-index the workspace | – | ✓ | – | – |
| Members, invitations, roles | view | manage | view | view |
| API keys | – | ✓ | ✓ | – |
| Workspace settings (quality opt-in) | – | ✓ | – | – |
| Audit log | – | ✓ | – | – |
