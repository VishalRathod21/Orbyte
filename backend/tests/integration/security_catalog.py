"""Catalog-wide security invariants, reusable against any migrated database (M1 closeout, M2).

Each check queries ``pg_catalog`` directly, so it covers every table, function and trigger,
including ones added later, rather than a hand-picked list.

M2 (migration 0011, approved contract B2): the M1 rule "no SECURITY DEFINER code" becomes an
**exact allowlist**. Only the approved gateway ledger functions may be definers, each owned by the
NOLOGIN role ``nexus_ledger``, with a fixed ``search_path`` (``pg_temp`` last), no dynamic SQL,
and EXECUTE for nobody except the two named grants. Every other invariant is unchanged and now
also applies to the two M2 roles.

Milestone 4.1 (migration 0028): the allowlist gains the retention purge functions, owned by the
NOLOGIN ``nexus_retention`` and executable only by ``nexus_purge`` (the trigger function by
nobody). ``nexus_purge`` is held to every runtime-role invariant (it has no table privilege at
all); ``nexus_retention`` holds DELETE on exactly the retained tables, checked as an exact list.

Milestone 5 (migration 0029): the allowlist gains the task-recovery scan and the durable
schedule's functions, owned by the NOLOGIN ``nexus_dispatch`` and executable only by
``nexus_app`` (each refuses outside the platform context). ``nexus_dispatch`` deletes from exactly
its own two tables (settled recovery rows, finished schedule runs), checked as an exact list.
"""

from __future__ import annotations

from typing import Final

import asyncpg

APP: Final = "nexus_app"
OWNER: Final = "nexus_owner"
RECON: Final = "nexus_recon"
LEDGER: Final = "nexus_ledger"
PURGE: Final = "nexus_purge"
RETENTION: Final = "nexus_retention"
DISPATCH: Final = "nexus_dispatch"
RUNTIME_ROLES: Final = (APP, RECON, LEDGER, PURGE)
HEAD: Final = "0029"
# Milestone 5: the only tables nexus_dispatch may delete from.
DISPATCH_DELETE_TABLES: Final = frozenset({"scheduled_job_runs", "task_recovery"})
# Milestone 4.1: the only tables any non-owner role may delete from, and only nexus_retention.
RETENTION_DELETE_TABLES: Final = frozenset(
    {
        "agent_run_events", "agent_runs", "approval_requests", "audit_log",
        "conversation_messages", "conversations", "document_chunks", "document_ingestion_progress",
        "document_ingestions", "document_judge_verdicts", "document_screening_history",
        "document_trust", "retention_ledger_outbox", "retention_purge_intents",
    }
)  # fmt: skip

SECURITY_TRIGGERS: Final = frozenset(
    {
        "trg_api_keys_revocation_final",
        "trg_api_keys_role",
        "trg_api_keys_zz_authority",
        "trg_audit_log_no_truncate",
        "trg_audit_log_no_update_delete",
        "trg_auth_sessions_revocation_final",
        "trg_invitations_lifecycle",
        "trg_invitations_role_tenant",
        "trg_invitations_zz_authority",
        "trg_memberships_revoke_creator_keys",
        "trg_memberships_role_tenant",
        "trg_memberships_zz_invariants",
        # M2 (0011)
        "trg_budget_counters_no_truncate",
        "trg_budgets_counter_sync",
        "trg_budgets_lock",
        "trg_budgets_no_truncate",
        "trg_budgets_validate",
        "trg_catalog_active_lock",
        "trg_catalog_deployments_immutable",
        "trg_catalog_deployments_no_truncate",
        "trg_catalog_versions_immutable",
        "trg_catalog_versions_no_truncate",
        "trg_llm_attempt_due_no_truncate",
        "trg_llm_attempt_outcomes_immutable",
        "trg_llm_attempt_outcomes_no_truncate",
        "trg_llm_attempt_outcomes_settle",
        "trg_llm_attempt_outcomes_settled",
        "trg_llm_attempts_admit",
        "trg_llm_attempts_due",
        "trg_llm_attempts_immutable",
        "trg_llm_attempts_no_truncate",
        "trg_platform_budget_active_lock",
        "trg_platform_budget_active_sync",
        "trg_platform_budget_versions_immutable",
        "trg_platform_budget_versions_no_truncate",
        # G1 (0012)
        "trg_llm_usage_events_immutable",
        "trg_llm_usage_events_no_truncate",
        # G2.1 (0013)
        "trg_documents_no_truncate",
        "trg_documents_soft_delete",
        # G2.2 (0014)
        "trg_document_chunks_immutable",
        "trg_document_chunks_no_truncate",
        "trg_document_ingestions_guard",
        "trg_document_ingestions_no_truncate",
        # G2.10 (0015)
        "trg_document_trust_guard",
        # (trg_document_trust_no_delete: replaced by trg_document_trust_retention_delete, 0028)
        "trg_document_trust_no_truncate",
        # G3.5 C (0016)
        "trg_document_ingestion_progress_guard",
        # (..._no_delete: replaced by trg_document_ingestion_progress_retention_delete, 0028)
        "trg_document_ingestion_progress_no_truncate",
        # G3.5 A3 (0017)
        "trg_document_judge_verdicts_immutable",
        "trg_document_judge_verdicts_no_truncate",
        "trg_document_screening_history_immutable",
        "trg_document_screening_history_no_truncate",
        # Phase 5 (0023)
        "trg_agents_guard",
        "trg_agents_no_truncate",
        "trg_agent_runs_guard",
        "trg_agent_runs_no_truncate",
        "trg_agent_run_events_seq",
        "trg_agent_run_events_immutable",
        "trg_agent_run_events_no_truncate",
        # Phase 6 (0024)
        "trg_tools_guard",
        "trg_tools_no_truncate",
        # Phase 7 (0025)
        "trg_approval_requests_guard",
        "trg_approval_requests_no_truncate",
        # Phase 8 (0026)
        "trg_eval_runs_guard",
        "trg_eval_datasets_immutable",
        "trg_eval_cases_immutable",
        "trg_eval_results_immutable",
        "trg_eval_results_no_truncate",
        # Milestone 4.1 (0028): the retention exceptions and the new tables' guards.
        "trg_document_chunks_retention_delete",
        "trg_document_chunks_not_purged",
        "trg_document_screening_history_retention_delete",
        "trg_document_judge_verdicts_retention_delete",
        "trg_conversation_messages_retention_delete",
        "trg_agent_run_events_retention_delete",
        "trg_document_trust_retention_delete",
        "trg_document_ingestion_progress_retention_delete",
        "trg_eval_results_redaction",
        "trg_documents_retention_schedule",
        "trg_legal_holds_guard",
        "trg_legal_holds_no_delete",
        "trg_legal_holds_no_truncate",
        "trg_tenant_retention_settings_stamp",
        "trg_tenant_retention_settings_no_truncate",
        "trg_retention_document_purges_guard",
        "trg_retention_document_purges_no_truncate",
        "trg_retention_purge_log_immutable",
        "trg_retention_purge_log_no_truncate",
        # Milestone 4.1 closure: the deletion-ledger outbox and its triggers.
        "trg_conversations_retention_ledger",
        "trg_api_keys_retention_ledger",
        "trg_memberships_retention_ledger",
        "trg_retention_purge_log_ledger",
        "trg_retention_ledger_outbox_no_truncate",
        # Final follow-up (ledger durability): the write-ahead purge intents.
        "trg_retention_purge_intents_no_truncate",
    }
)
# Internal functions the runtime role must never call directly.
PRIVILEGED_FUNCTIONS: Final = frozenset(
    {
        "nexus_seed_system_roles",
        "nexus_membership_invariants",
        "nexus_assignment_authority",
        "nexus_revoke_creator_api_keys",
        "nexus_api_key_revocation_final",
        "nexus_session_revocation_final",
        "nexus_invitation_lifecycle",
        # M2 (0011)
        "nexus_llm_admit",
        "nexus_llm_due_enqueue",
        "nexus_llm_settle",
        "nexus_llm_settle_after",
        "nexus_budget_counter_sync",
        "nexus_platform_limits_sync",
        "nexus_freeze_counter",
        "nexus_unfreeze_counter",
        "nexus_budget_mutation_lock",
        "nexus_budget_validate",
        "nexus_config_activation_lock",
        "nexus_immutable_row",
        "nexus_gateway_audit_scope_ok",
        # G2.1 (0013)
        "nexus_document_soft_delete",
        # G2.2 (0014)
        "nexus_document_ingestion_guard",
        # G2.10 (0015)
        "nexus_document_trust_guard",
        # G3.5 C (0016)
        "nexus_document_ingestion_progress_guard",
        # Phase 5 (0023)
        "nexus_agent_guard",
        "nexus_agent_run_guard",
        "nexus_agent_run_event_seq",
        # Phase 6 (0024)
        "nexus_tool_guard",
        # Phase 7 (0025)
        "nexus_approval_guard",
        # Phase 8 (0026)
        "nexus_eval_run_guard",
        # Milestone 4.1 (0028): retention guards and helpers (nexus_retention_is_owner excepted:
        # nexus_app evaluates it in the owner-only settings policies).
        "nexus_retention_delete_guard",
        "nexus_retention_eval_result_guard",
        "nexus_retention_audit_guard",
        "nexus_legal_hold_guard",
        "nexus_retention_settings_stamp",
        "nexus_retention_schedule_guard",
        "nexus_retention_chunk_insert_guard",
        "nexus_retention_lock_key",
        "nexus_retention_tenant",
        "nexus_retention_platform",
        "nexus_retention_require_platform",
        "nexus_retention_days",
        "nexus_retention_held",
        "nexus_retention_lock",
        "nexus_retention_intent_payload",
        "nexus_retention_require_document_intent",
    }
)
# The exact SECURITY DEFINER allowlist (signature -> roles allowed to EXECUTE besides the owner).
DEFINER_FUNCTIONS: Final[dict[str, frozenset[str]]] = {
    "nexus_llm_admit()": frozenset(),
    "nexus_llm_due_enqueue()": frozenset(),
    "nexus_llm_settle()": frozenset(),
    "nexus_llm_settle_after()": frozenset(),
    "nexus_budget_counter_sync()": frozenset(),
    "nexus_platform_limits_sync()": frozenset(),
    "nexus_freeze_counter(text)": frozenset({RECON}),
    "nexus_unfreeze_counter(text,uuid)": frozenset({OWNER}),
}
_TS = "timestamp with time zone"
# Milestone 4.1: the retention purge functions (owned by nexus_retention; EXECUTE: nexus_purge).
RETENTION_DEFINER_FUNCTIONS: Final[dict[str, frozenset[str]]] = {
    # Trigger functions: executable by nobody.
    "nexus_retention_schedule_document()": frozenset(),
    "nexus_retention_ledger_conversation()": frozenset(),
    "nexus_retention_ledger_api_key()": frozenset(),
    "nexus_retention_ledger_membership()": frozenset(),
    "nexus_retention_ledger_purge()": frozenset(),
    **{
        sig: frozenset({PURGE})
        for sig in (
            "nexus_retention_tenants()", "nexus_retention_policy()",
            "nexus_retention_schedule_missing(integer)", "nexus_retention_due_documents(integer)",
            "nexus_retention_claim_document(uuid)",
            "nexus_retention_record_document_step(uuid,text)",
            "nexus_retention_fail_document(uuid,text)",
            "nexus_retention_finish_document(uuid,text,jsonb)",
            "nexus_retention_purge_conversations(uuid,integer,text)",
            "nexus_retention_purge_agent_runs(uuid,integer,text)",
            "nexus_retention_redact_eval_answers(uuid,integer,text)",
            "nexus_retention_purge_audit(uuid,integer,text)",
            "nexus_retention_intent_open(text,uuid)", "nexus_retention_intent_durable(uuid)",
            "nexus_retention_intent_restore(uuid,text,uuid,jsonb)",
            "nexus_retention_failed_login_batch(integer)",
            "nexus_retention_pseudonymise_failed_logins(uuid[],text[],text)",
            "nexus_retention_report()",
            "nexus_retention_outbox_claim(integer)", "nexus_retention_outbox_done(bigint[])",
            "nexus_retention_reapply_api_key_revocation(uuid)",
            "nexus_retention_revoke_sessions()",
            f"nexus_retention_reapply_document_deletion(uuid,{_TS},text,uuid,uuid,{_TS})",
            "nexus_retention_reapply_document_purge(uuid)",
            "nexus_retention_reapply_conversation_deletion(uuid)",
            "nexus_retention_user_tenants(uuid)",
            "nexus_retention_purge_user_conversations(uuid,uuid,text)",
            "nexus_retention_pseudonymise_user(uuid,uuid,text)",
        )
    },
}  # fmt: skip
# Milestone 5: owned by nexus_dispatch; EXECUTE: nexus_app only.
DISPATCH_DEFINER_FUNCTIONS: Final[dict[str, frozenset[str]]] = {
    sig: frozenset({APP})
    for sig in (
        "nexus_recovery_scan(integer,integer,integer,integer,integer,integer,integer)",
        "nexus_recovery_resolve()",
        "nexus_schedule_claim(jsonb,text,integer)",
        "nexus_schedule_mark(uuid,text,text)",
        "nexus_schedule_status()",
    )
}
DEFINER_SEARCH_PATH: Final = ["search_path=pg_catalog, public, pg_temp"]


async def assert_definer_allowlist(conn: asyncpg.Connection) -> None:
    """Exactly the approved definers exist, with the approved owner, settings and ACL."""
    rows = await conn.fetch(
        "SELECT p.oid, p.oid::regprocedure::text AS sig, "
        "pg_get_userbyid(p.proowner) AS owner, p.proconfig, p.prosrc "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.prosecdef ORDER BY 2"
    )
    approved = {**DEFINER_FUNCTIONS, **RETENTION_DEFINER_FUNCTIONS, **DISPATCH_DEFINER_FUNCTIONS}
    assert {r["sig"] for r in rows} == set(approved), sorted(r["sig"] for r in rows)
    for r in rows:
        owner = (
            RETENTION if r["sig"] in RETENTION_DEFINER_FUNCTIONS
            else DISPATCH if r["sig"] in DISPATCH_DEFINER_FUNCTIONS
            else LEDGER
        )  # fmt: skip
        assert r["owner"] == owner, r["sig"]
        assert list(r["proconfig"] or []) == DEFINER_SEARCH_PATH, r["sig"]
        # No dynamic SQL: every statement is fixed at migration time.
        assert "EXECUTE " not in r["prosrc"].upper().replace("EXECUTE FUNCTION", ""), r["sig"]
        allowed = approved[r["sig"]]
        for role in ("public", APP, RECON, OWNER, PURGE):
            can = await conn.fetchval(
                "SELECT has_function_privilege($1, $2::oid, 'EXECUTE')", role, r["oid"]
            )
            assert can == (role in allowed), (r["sig"], role)


async def assert_runtime_role_locked_down(conn: asyncpg.Connection) -> None:
    """Run as the migration role (or superuser) against a database migrated to head."""
    assert await conn.fetchval("SELECT version_num FROM alembic_version") == HEAD

    # 1. Every application table has RLS enabled AND forced (binds the owner too).
    unprotected = await conn.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
        "AND c.relname <> 'alembic_version' "
        "AND NOT (c.relrowsecurity AND c.relforcerowsecurity)"
    )
    assert [r["relname"] for r in unprotected] == []

    # 2. No runtime role holds a destructive or schema-level table privilege anywhere, and none
    #    holds any privilege at all on migration state.
    for role in RUNTIME_ROLES:
        destructive = await conn.fetch(
            "SELECT c.relname, p.priv FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN unnest(ARRAY['DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p(priv) "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
            "AND has_table_privilege($1, c.oid, p.priv)",
            role,
        )
        assert [(r["relname"], r["priv"]) for r in destructive] == [], role
        assert not await conn.fetchval(
            "SELECT has_table_privilege($1, 'public.alembic_version', 'SELECT')", role
        ), role

    # 2b. Milestone 4.1: the retention definer role deletes from exactly the retained tables and
    #     holds no TRUNCATE, REFERENCES or TRIGGER anywhere.
    retention = await conn.fetch(
        "SELECT c.relname, p.priv FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN unnest(ARRAY['DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p(priv) "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
        "AND has_table_privilege($1, c.oid, p.priv)",
        RETENTION,
    )
    assert {r["relname"] for r in retention} == RETENTION_DELETE_TABLES
    assert {r["priv"] for r in retention} == {"DELETE"}

    # 2c. Milestone 5: the dispatch definer role deletes from exactly its own two tables.
    dispatch = await conn.fetch(
        "SELECT c.relname, p.priv FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN unnest(ARRAY['DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p(priv) "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
        "AND has_table_privilege($1, c.oid, p.priv)",
        DISPATCH,
    )
    assert {r["relname"] for r in dispatch} == DISPATCH_DELETE_TABLES
    assert {r["priv"] for r in dispatch} == {"DELETE"}

    # 3. SECURITY DEFINER code: exactly the approved allowlist (was: none, before M2).
    await assert_definer_allowlist(conn)

    # 4. Privileged internals are not executable by the runtime role.
    executable = await conn.fetch(
        "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = ANY($2::text[]) "
        "AND has_function_privilege($1, p.oid, 'EXECUTE')",
        APP,
        sorted(PRIVILEGED_FUNCTIONS),
    )
    assert [r["proname"] for r in executable] == []

    # 5. Role boundaries: no membership in another Nexus role, no CREATE or TEMP anywhere, and
    #    least-privilege attributes. nexus_owner may SET ROLE nexus_ledger but never inherits it.
    for role in RUNTIME_ROLES:
        for other in (OWNER, *RUNTIME_ROLES):
            if other != role:
                assert not await conn.fetchval(
                    "SELECT pg_has_role($1, $2, 'MEMBER')", role, other
                ), (role, other)
        assert not await conn.fetchval(
            "SELECT has_schema_privilege($1, 'public', 'CREATE')", role
        ), role
        for priv in ("CREATE", "TEMPORARY"):
            assert not await conn.fetchval(
                "SELECT has_database_privilege($1, current_database(), $2)", role, priv
            ), (role, priv)
        attrs = await conn.fetchrow(
            "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolinherit, rolreplication "
            "FROM pg_roles WHERE rolname = $1",
            role,
        )
        assert dict(attrs) == {
            "rolsuper": False, "rolbypassrls": False, "rolcreaterole": False,
            "rolcreatedb": False, "rolinherit": False, "rolreplication": False,
        }, role  # fmt: skip
    assert not await conn.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", LEDGER)
    assert await conn.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", RECON)
    # Milestone 4.1: the retention definer role never logs in; the purge role does.
    assert not await conn.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", RETENTION)
    assert await conn.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", PURGE)
    retention_attrs = await conn.fetchrow(
        "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolinherit, rolreplication "
        "FROM pg_roles WHERE rolname = $1",
        RETENTION,
    )
    assert not any(dict(retention_attrs).values())
    # Milestone 5: the dispatch definer role never logs in and has no elevated attribute.
    dispatch_attrs = await conn.fetchrow(
        "SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolinherit, "
        "rolreplication FROM pg_roles WHERE rolname = $1",
        DISPATCH,
    )
    assert not any(dict(dispatch_attrs).values())
    members = await conn.fetch(
        "SELECT pg_get_userbyid(m.member) AS member, pg_get_userbyid(m.roleid) AS role, "
        "m.inherit_option, m.set_option, m.admin_option FROM pg_auth_members m "
        "WHERE pg_get_userbyid(m.roleid) IN ($1, $2, $3, $4, $5, $6, $7) "
        "OR pg_get_userbyid(m.member) IN ($2, $3, $4, $5, $6, $7) ORDER BY 2",
        OWNER, APP, RECON, LEDGER, PURGE, RETENTION, DISPATCH,
    )  # fmt: skip
    assert [dict(r) for r in members] == [
        {"member": OWNER, "role": DISPATCH, "inherit_option": False, "set_option": True,
         "admin_option": False},
        {"member": OWNER, "role": LEDGER, "inherit_option": False, "set_option": True,
         "admin_option": False},
        {"member": OWNER, "role": RETENTION, "inherit_option": False, "set_option": True,
         "admin_option": False},
    ]  # fmt: skip

    # 6. Every security trigger exists and is enabled.
    triggers = {
        r["tgname"]: r["tgenabled"]
        for r in await conn.fetch(
            "SELECT tgname, tgenabled::text AS tgenabled FROM pg_trigger WHERE NOT tgisinternal"
        )
    }
    missing = SECURITY_TRIGGERS - set(triggers)
    disabled = {name for name in SECURITY_TRIGGERS & set(triggers) if triggers[name] != "O"}
    assert missing == set()
    assert disabled == set()

    # 7. No policy uses pg_trigger_depth() as authorization (G2-1).
    depth = await conn.fetch(
        "SELECT tablename, policyname FROM pg_policies WHERE schemaname = 'public' "
        "AND (coalesce(qual, '') ILIKE '%pg_trigger_depth%' "
        "OR coalesce(with_check, '') ILIKE '%pg_trigger_depth%')"
    )
    assert [dict(r) for r in depth] == []
