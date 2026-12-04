# ADR-0021: Provider credentials from the environment; offline testing

- **Status:** Accepted (M2 contract approved 2026-11-22). Implemented in M2 step 5.
- **Date:** 2026-11-22
- **Supersedes:** the encrypted per-tenant `provider_credentials` table of plan §4.3 and the
  envelope-encryption bullet of §6.2, for M2.

## Context
Platform provider keys are the most valuable secrets in the system: whoever holds them can spend
without any Nexus budget check. M2 must also be fully testable without network access, provider
accounts or real keys.

## Decision
- **Platform keys come only from the environment** (or a secret store that injects environment
  variables), under Nexus-prefixed names (exact names are defined with the adapter in step 5 and
  documented in configuration.md). They are never stored in
  the database, never returned by any API, never logged, and are passed to LiteLLM explicitly per
  call (never through ambient SDK variables).
- **Bare SDK variables are refused** outside development: startup fails in staging and production if
  `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` is set, so an ambient key can't silently become the
  platform key.
- **No tenant-supplied (BYO) credentials in M2**; no credentials table.
- **Offline tests:** a test-only ASGI fake provider (OpenAI- and Anthropic-shaped chat, streaming,
  usage fields, error mapping) asserts the explicit key passing and checks the database for each
  attempt's committed intent (proving provider calls happen only after admission). Network sockets
  are blocked in the suite. LiteLLM is configured so that importing it fetches nothing (verified by
  a socket-blocking test in step 5).
- **Live smoke tests are deferred** (approved B3): the M2 exit criterion is the offline contract
  suite. A gated live check can be added later with explicit approval and token caps.
- **Secret hygiene:** the M1 secret-hygiene test extends to provider keys (S-22).

## Consequences
- Key rotation is a redeploy; there is no in-database rotation workflow.
- Tenants can't bring their own provider accounts until a later milestone designs per-tenant
  credentials (with envelope encryption, as plan §6.2 sketched).
- CI never needs provider accounts or spends money.

## Alternatives considered
- **Encrypted credentials in PostgreSQL:** adds a key-management system and a high-value table to
  protect, with no M2 requirement for it. Deferred.
- **Ambient SDK environment variables:** easy to leak into the wrong process; refused outside
  development.
