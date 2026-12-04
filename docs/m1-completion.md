# M1 completion review: identity, tenancy, RBAC, audit

Final review for milestone M1 (plan §18, §18.11 delivery steps 1–10; ADR-0011 to ADR-0018).
Status: **implementation complete and verified locally; awaiting owner approval.** Not deployed,
and not load-tested (see [operations.md](operations.md#production-deployment-requirements-not-yet-verified)).

## 1. Completion checklist
Each item names where it is enforced and the test that proves it, not just that a unit test
exists.

| # | Requirement (plan / ADR) | Enforced by | Proven by |
|---|---|---|---|
| 1 | Tenant context only through `scoped`/`preauth` scopes; runtime guard (§18.2, ADR-0011) | `core/tenancy.py`, import-linter contract | `test_tenancy.py`, `test_m1_closeout.py::test_raw_connection_without_context_sees_nothing` |
| 2 | Context resets per transaction and on pool reuse (§18.2) | transaction-local settings, check-in hook | `test_tenancy.py` pool tests; `test_tenant_tasks.py::test_failed_task_rolls_back_and_leaks_no_context` (1-connection pool) |
| 3 | Pre-auth lookups: read-only, single capability (§18.3) | RLS policies 0003, `PreauthLookup` | `test_identity_schema.py` pre-auth tests |
| 4 | RLS ENABLE + FORCE on every table; least-privilege grants (§18.4a/18.5) | migrations 0003/0005 | `security_catalog.py` (catalog-wide), `test_identity_schema.py` grants |
| 5 | Runtime role can't escape RLS (D1) | role attributes, no CREATE/DELETE/TRUNCATE, no SECURITY DEFINER | `test_m1_closeout.py` (14 escape attempts, `row_security=off`, GRANT) |
| 6 | Composite FKs prevent cross-tenant references (§18.4) | 0003 | `test_identity_schema.py` |
| 7 | Migration role separate; `alembic_version` owner-only (0004, ADR-0009) | grants | `test_migration_state.py` |
| 8 | Clean and M0 → head migrations; round trip (step 10) | migrations 0001–0010 | `test_m1_closeout.py` migration tests |
| 9 | Argon2id, generic errors, dummy-hash timing (§18.7) | `passwords.py` | `test_passwords.py`, `test_auth_api.py` |
| 10 | EdDSA JWT, JWKS, rotation via previous keys (D7, §18.9) | `tokens.py` | `test_jwt.py`, `test_auth_api.py::test_jwks_*` |
| 11 | Refresh rotation, strict reuse detection revokes session (D6) | `IdentityService.refresh` | `test_auth_api.py`, `test_session_revocation.py` |
| 12 | Signed double-submit CSRF on refresh/logout (§18.6, U4) | `csrf.py` | `test_csrf_and_opaque.py`, `test_auth_api.py` |
| 13 | Fail-closed rate limiting, no lockout (D9, U3) | `rate_limit.py` | `test_rate_limiter.py`, `test_invitations_api.py` |
| 14 | Per-request authorization from DB state (D4) | `resolve_principal` | `test_authorization.py` full matrix |
| 15 | Route authentication classes (§18.7) | `deps.require`, `current_user_principal` | `test_m1_closeout.py` route-class tests (every route classified) |
| 16 | API-key restrictions (roles, forbidden permissions, session-only management) (§18.7, U6) | `Principal.for_api_key`, `check_api_key_role`, triggers | `test_authorization.py`, `test_management_api.py` |
| 17 | No self role change; rank ceiling; last owner (ADR-0014) | service + 0006/0007/0009 triggers | `test_authorization.py`, `test_management_api.py` |
| 18 | Actorless contexts fail closed; purposes bound to actor types (ADR-0015/0018) | 0007, `PURPOSE_ACTORS` | `test_authorization.py`, `test_tenancy.py` (unit) |
| 19 | Removed member's keys revoked atomically with per-key audit (ADR-0015) | service + 0007 backstop | `test_authorization.py`, `test_management_api.py` |
| 20 | Session and API-key revocation final (ADR-0015/0016) | 0007, 0008 | `test_session_revocation.py`, `test_authorization.py` |
| 21 | Invitations: hashed, single-use, expiring, raw-token proof (ADR-0017) | 0009, 0010 | `test_invitations_api.py`, `test_invitation_backstop.py`, `test_invitation_forgery.py` |
| 22 | Management API: tenant, members, roles, invitations, API keys, audit log (§18.10) | `management*.py`, `audit/query.py` | `test_management_api.py`, `test_audit_log_api.py` |
| 23 | Audit: same-transaction for changes, independent for rejections, append-only (§18.8, ADR-0013) | `AuditService`, 0005 | `test_audit_schema.py`, rollback tests across suites |
| 24 | Secrets never in logs, errors, audit, CLI args (§18.8) | redaction, `SecretStr`, CLI design | `test_secret_hygiene.py`, `test_redaction.py`, CLI tests |
| 25 | `tenant_task` with validated context, retries, idempotency (§18.2, ADR-0018) | `tasks/tenancy.py` | `test_tenant_tasks.py` (real worker), unit tests |
| 26 | Operator CLI: reset-password, bootstrap-tenant, sessions revoke-all, keys generate-jwt (U1, D3, §18.9) | `cli.py`, `identity/operator.py` | `test_operator_reset.py`, `test_operator_bootstrap_sessions.py` |
| 27 | Compose, environment, docs (step 9) | compose file, `configuration.md` (all 49 settings documented) | compose smoke (§3 below) |
| 28 | Health, readiness, graceful shutdown (M0) | `health.py`, uvicorn/Celery | compose smoke: `/readyz` checks, exit code 0 on stop |

Out of scope for M1 (plan §18.11): SSO, MFA, custom roles, email delivery, Redis permission cache,
CORS and the frontend (M8), platform-admin endpoints.

## 2. Threat-model review (step 10 security closeout)
| Threat | Controls | Result |
|---|---|---|
| Cross-tenant access / RLS bypass | FORCE RLS everywhere, explicit tenant filters, composite FKs, no BYPASSRLS, no SECURITY DEFINER, runtime role can't SET ROLE, change schema or disable triggers | No bypass found. Catalog-wide checks pass on clean and M0-upgraded databases. |
| Missing or malformed tenant context | Runtime guard; NULL context means zero rows; `nexus_ctx_uuid` ignores malformed values | Raw connection sees zero rows in all 8 tenant tables; an injection string in `app.tenant_id` is inert. |
| Unauthenticated / under-authorized requests | Per-request principal; route classes; service re-checks; database backstops | Every route classified; 401/403/400 enforced for every route. |
| API-key privilege escalation | Allowed roles, forbidden-permission set, session-only management, actorless triggers | Keys get 403 on every session-only route and can't mint keys or read the audit log. |
| Session / refresh-token replay | Strict reuse detection, final revocation, per-request session check | Reuse revokes the session; revoked sessions can't be reactivated by any role. |
| Invitation-token forgery / reuse | Hash at rest, single use, expiry, finality, raw-token proof in PostgreSQL | **Found and fixed in step 7 review** (migration 0010): token-less acceptance via a claimed `app.user_id`. Now rejected. |
| Last-owner removal / role escalation | Service policy + 0006/0007/0009 triggers, advisory lock | Concurrent demotions can't orphan a tenant; admins can't touch owners; no self-promotion via invitations. |
| Task payload forgery / unauthorized execution | Enqueue from principal + permission; execution-side validation; tenant re-check; task purpose without user | Forged messages are dead-lettered and audited. **Residual:** anyone who can publish to the broker can trigger a valid tenant's task (accepted). |
| Operator CLI misuse | Prompted passwords only; operator audit in the same transaction; per-tenant scopes; no new runtime privilege | No secret accepted as an argument; refusals change nothing; audit failure rolls back. |
| Secret leakage | `SecretStr` settings, log/audit redaction, generic errors, one-time display | End-to-end scan of logs, error bodies and audit found no secret. |
| Database privilege escalation / role boundaries | Migration role only for `nexus migrate`; runtime role locked down; bootstrap re-run can't re-grant | M0-era grants are fully narrowed by the migrations (identical grant snapshot to a fresh head database). |

**Step 9 findings:**
- **Documentation gaps** (no operations, access or task docs; README still said M0): fixed.
- **Untested M0 → head upgrade path:** added; passes.
- **No catalog-wide privilege sweep:** added; passes.
- **No route-class completeness guard:** added; passes.
- **No end-to-end secret scan:** added; passes.
- **Operational discovery:** forced RLS makes `pg_dump` as the migration role fail, so backups need
  the superuser or a dedicated backup role. Documented in operations.md.
- **Intermittent suite failures, root-caused and fixed (test harness only; no product defect):**
  1. **Exit code 1 after all tests passed.** Celery `AsyncResult` objects for deliberately
     dead-lettered tasks were collected only at interpreter shutdown, after the Redis container
     stopped. `__del__` then retried the result backend for about 50 s and raised an unraisable
     exception. Reproduced deterministically in `test_tenant_tasks.py`; fixed by collecting them
     after each test while Redis is up.
  2. **Occasional 503 at test setup.** A fresh app's first Redis connect exceeded the 3 s connect
     timeout on a loaded Windows + Docker Desktop host. A new diagnostic log line,
     `rate_limiter_redis_error`, showed redis-py `TimeoutError: Timeout connecting to server`
     after 4.08 s. Ruled out: port exhaustion (peak 614 `TIME_WAIT` of 16,384 ports) and the
     localhost IPv6 penalty (2 ms at rest). Integration tests now use a 10 s connect budget;
     production keeps 3 s. The limiter still fails closed. This is very likely the earlier
     unidentified single error too.
  3. **Test-construction flake** in the new secret-hygiene test: its "forged" invitation token
     equalled the real one in about 1 run in 16 (base64url tail distribution). Fixed
     deterministically.
- **Operability improvement:** the rate limiter now logs the Redis exception type when it fails
  closed (credentials never logged; regression-tested).
- **No product security defects found in step 9.**

## 3. Final validation record (2026-11-22)
| # | Check | Command | Outcome |
|---|---|---|---|
| 1 | Full M0–M1 suite with coverage, 3 consecutive runs | `uv run pytest -p no:randomly -ra --cov=nexus` | **1680 passed** each run; exit 0; **92 %** coverage; 0 skipped; 0 unraisable; no leftover containers |
| 2 | PostgreSQL + pgvector (Testcontainers, `pgvector/pgvector:0.8.0-pg16`) | included in 1 | pass (`test_database.py` checks `vector` distance as `nexus_app`) |
| 3 | Redis + RabbitMQ (real worker, dead-letter queues, retries, idempotency) | included in 1 | pass (`test_worker.py`, `test_tenant_tasks.py`) |
| 4 | Migrations: clean → head, M0 (0001, M0 `bootstrap.sql`) → head, base ↔ head | included in 1 | pass; identical runtime grants to a database created at head |
| 5 | Ruff and formatting | `uv run ruff check .` / `uv run ruff format --check .` | pass (126 files) |
| 6 | Strict mypy | `uv run mypy src tests` | pass (114 files) |
| 7 | Import-linter | `uv run lint-imports` | 4 kept, 0 broken |
| 8 | All pre-commit hooks | `uv run --project backend pre-commit run --all-files` | pass |
| 9 | Gitleaks: history (as CI) and every commit-eligible working-tree file | `gitleaks git /repo`; `gitleaks dir` on an export of `git ls-files -co --exclude-standard` | no leaks (1 commit; 176 files; `.env` excluded) |
| 10 | Compose: build, start, health, end-to-end, shutdown | `docker compose … --profile app up -d --build --wait` + smoke | all services healthy; `/readyz` database, Redis and broker healthy; JWKS public EdDSA only; signup, session, API-key 403s, audit; tenant task via worker; forged task rejected; `bootstrap-tenant`, `revoke-all` (token 401 afterwards), `keys generate-jwt` in container; api, worker and beat exit 0 on stop |
| 11 | Runtime privilege and RLS checks | included in 1 (`security_catalog.py`, `test_m1_closeout.py`) | pass |
| 12 | CI equivalents | compose `config --quiet`; Trivy `--severity CRITICAL,HIGH --ignore-unfixed` on `nexus-backend:dev` | valid; 0 HIGH / 0 CRITICAL |

Logs were retained in the session scratchpad (`m1_final_*.log`, `m1_final_static.log`,
`m1_final_gitleaks.log`, `compose_*.log`), including the preserved tracebacks of the intermittent
errors (`intermittent_*.log`).
