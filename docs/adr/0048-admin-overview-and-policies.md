# ADR-0048: Admin overview, workspace policy switches, usage in Activity

- **Status:** Accepted (Phase 9, admin and governance)
- **Date:** 2026-11-28

## Context
Owners and admins could manage members, keys, trust and settings, and read the audit log, but
had no single view of the workspace, no way to turn the new agent and tool capabilities off, and
no view of model usage in the app.

## Decision
1. **`GET /v1/admin/overview`** (`tenant:update`: owners and admins; never API keys): members by
   role, documents by ingestion status and trust level, agents and runs in the last 30 days,
   pending approvals, tools, evaluations, model usage for 30 days and the policy switches.
   Counts and switches only: no document names, questions or answers.
2. **Policy switches** in the existing workspace settings (`PATCH /v1/tenant`, `tenant:update`,
   audited): `agents_enabled` and `tools_enabled`, **on unless set to exactly `false`** (existing
   workspaces keep working). Agents off: starting a run is refused (403
   `agents_disabled_by_policy`) and a queued run fails at claim. Tools off: discovery and
   registration are refused (403 `tools_disabled_by_policy`), registered tools report that reason,
   and agents naming them cannot start or run. Built-in document search is unaffected.
3. **Activity page**: owners and admins (`billing:read`) see model usage for 30 days above the
   audit log (calls, failures, tokens, known cost with the number of calls without a price, and a
   per-model table with the share made by background tasks).

## Not decided here (needs the owner)
- **Retention and purge** of conversations, agent runs and evaluation results. Deleting user
  content is irreversible and every table involved is append-only by design; a purge needs its
  own reviewed purpose and the owner's decision on periods and scope.
- Per-workspace quotas editable by admins (today: deployment settings).
