"""Single entrypoint for every process role in the one backend image.

nexus api                # FastAPI via uvicorn
nexus worker [args...]   # Celery worker (extra args passed to celery)
nexus beat [args...]     # Celery beat (run exactly ONE instance)
nexus migrate [--revision head] [--config alembic.ini]   # one-off migration job
nexus users reset-password --email EMAIL --tenant SLUG  # operator password reset (U1)
nexus bootstrap-tenant --slug SLUG --name NAME --owner-email EMAIL  # new tenant + owner
nexus sessions revoke-all --tenant ID [--email EMAIL | --yes]   # revoke sessions
nexus keys generate-jwt [--kid KID]                     # new JWT signing key pair
nexus catalog validate|load FILE | activate VERSION     # model catalog (migration credentials)
nexus platform-budget validate|load FILE | activate VERSION   # platform ceilings (same)
nexus budgets unfreeze --counter KEY [--tenant ID]      # unfreeze a budget counter (same)
nexus embedding-model pull|verify --cache-dir DIR       # one-off model download job / offline check
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nexus.core.config import Settings


def _run_api() -> None:
    import uvicorn

    from nexus.core.config import get_settings

    settings = get_settings()
    uvicorn.run(
        "nexus.main:create_app",
        factory=True,
        host=settings.api_host,
        port=settings.api_port,
        log_config=None,  # our structlog configuration handles uvicorn logs
        proxy_headers=True,
        timeout_graceful_shutdown=settings.api_shutdown_grace_seconds,
        server_header=False,
    )


# The only worker shape allowed to hold an embedding model (G2.3, ADR-0026): the dedicated
# ingest-worker, consuming only the ingest queues (new documents first in the list, then the range
# chain of large ones, G3.5 C), one process running one task at a time.
EMBEDDING_WORKER_ARGS = frozenset(
    {"--queues=ingest,ingest_bulk", "--pool=threads", "--concurrency=1"}
)
# Phase 5 (ADR-0044): the agent-worker, the second shape that may embed. Agent runs search
# documents, so they need query embeddings; the general worker stays model-free. One process, one
# run at a time, one model instance; scale with replicas.
AGENT_WORKER_ARGS = frozenset({"--queues=agents", "--pool=threads", "--concurrency=1"})
# Milestone 2.1: the agent-resume-worker, the same runtime reserved for approval resumes. It
# consumes only agents_priority, so a resume never waits behind new runs or evaluations, and the
# agent-worker never waits behind resumes. A worker consuming both queues is refused: RabbitMQ
# would reserve one message per queue for it (per-consumer prefetch), parking work behind a
# busy worker.
AGENT_RESUME_WORKER_ARGS = frozenset(
    {"--queues=agents_priority", "--pool=threads", "--concurrency=1"}
)
EMBEDDING_WORKER_SHAPES = (EMBEDDING_WORKER_ARGS, AGENT_WORKER_ARGS, AGENT_RESUME_WORKER_ARGS)


def check_embedding_worker(settings: Settings, extra: Sequence[str]) -> None:
    """Refuse a worker with embedding settings unless it is the single-process ingest-worker,
    agent-worker or agent-resume-worker, and refuse to start it while its model cache is missing
    or altered (offline check)."""
    from nexus.core.config import ConfigurationError, EmbeddingProvider
    from nexus.modules.documents.embeddings import (
        BGE_SMALL_EN_V15,
        EmbeddingModelUnavailableError,
        verify_model_files,
    )

    if settings.embedding_provider is None:
        return
    if not any(set(extra) >= shape for shape in EMBEDDING_WORKER_SHAPES):
        raise ConfigurationError(
            "NEXUS_EMBEDDING_PROVIDER is set: only the dedicated ingest-worker, agent-worker or "
            "agent-resume-worker may embed, started with "
            + " or ".join(" ".join(sorted(shape)) for shape in EMBEDDING_WORKER_SHAPES)
        )
    if settings.embedding_provider is EmbeddingProvider.FASTEMBED:
        assert settings.embedding_cache_dir is not None  # noqa: S101 - enforced by settings
        try:
            verify_model_files(BGE_SMALL_EN_V15, settings.embedding_cache_dir)
        except EmbeddingModelUnavailableError as exc:
            raise ConfigurationError(f"{exc} (embedding-model-pull)") from None


def _run_celery(role: str, extra: Sequence[str]) -> None:
    from nexus.core.config import QdrantAccess, get_settings
    from nexus.worker import get_celery_app

    settings = get_settings()
    if role == "worker":
        # The worker owns every Qdrant mutation (ADR-0022). Checked here, before Celery starts:
        # exceptions raised in Celery signal handlers are logged, not fatal.
        settings.require_qdrant_access(QdrantAccess.ADMIN, process="worker")
        check_embedding_worker(settings, extra)
    get_celery_app().start(
        argv=[role, f"--loglevel={settings.log_level}", *extra],
    )


def _run_migrate(revision: str, config_path: str) -> None:
    from alembic import command
    from alembic.config import Config

    from nexus.core.config import MigrationSettings
    from nexus.core.logging import configure_logging, get_logger

    settings = MigrationSettings()
    configure_logging(settings.log_level, settings.log_format)
    log = get_logger("nexus.migrate")
    log.info("migration_started", target=revision)
    command.upgrade(Config(config_path), revision)
    log.info("migration_finished", target=revision)


def _operator_login() -> str:
    try:
        return getpass.getuser() or "unknown"
    except (OSError, KeyError):  # no login name available (e.g. some containers)
        return "unknown"


def _prompt_new_password() -> str:
    """Hidden interactive prompt, asked twice. Never argv, never a pipe (U1)."""
    if not sys.stdin.isatty():
        raise SystemExit("refusing: an interactive terminal is required to enter the password")
    first = getpass.getpass("New password: ")
    second = getpass.getpass("Repeat new password: ")
    if first != second:
        raise SystemExit("passwords do not match; nothing was changed")
    return first


def _run_users_reset_password(email: str, tenant: str) -> None:
    from nexus.core.config import get_settings
    from nexus.core.container import database_only
    from nexus.core.logging import configure_logging, get_logger
    from nexus.core.security.passwords import PasswordService
    from nexus.modules.audit.service import AuditService
    from nexus.modules.identity.operator import OperatorResetError, reset_password_by_operator

    new_password = _prompt_new_password()
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    log = get_logger("nexus.operator")
    login = _operator_login()

    async def run() -> None:
        async with database_only(settings) as db:
            result = await reset_password_by_operator(
                db=db,
                audit=AuditService(db),
                passwords=PasswordService(),
                email=email,
                tenant=tenant,
                new_password=new_password,
                operator_login=login,
            )
        log.info(
            "operator_password_reset",
            user_id=str(result.user_id),
            tenant_id=str(result.tenant_id),
            sessions_revoked=result.sessions_revoked,
        )
        print(  # noqa: T201 - CLI output
            f"Password reset for user {result.user_id} in organization {result.tenant_slug}; "
            f"{result.sessions_revoked} session(s) revoked."
        )

    try:
        asyncio.run(run())
    except OperatorResetError as exc:
        raise SystemExit(f"refused: {exc}") from None
    except Exception as exc:
        # Atomic: the hash, the revocations and the audit row commit together or not at all.
        log.error("operator_password_reset_failed", error=type(exc).__name__)
        raise SystemExit("password reset failed; nothing was changed") from None


def _run_keys_generate_jwt(kid: str | None) -> None:
    """Print a new Ed25519 JWT key pair (plan §18.9). Output goes to stdout only, never logs."""
    from nexus.core.security.keys import KeyFormatError, generate_ed25519_keypair

    try:
        pair = generate_ed25519_keypair(kid)
    except KeyFormatError as exc:
        raise SystemExit(f"refused: {exc}") from None
    print(  # noqa: T201 - operator output to a terminal; never logged
        "# Store the signing key in your secret store. Never commit it.",
        file=sys.stderr,
    )
    print(f"NEXUS_JWT_KEY_ID={pair.kid}")  # noqa: T201
    print(f"NEXUS_JWT_SIGNING_KEY={pair.private_key_b64}")  # noqa: T201
    print(f"# public key for NEXUS_JWT_PREVIOUS_PUBLIC_KEYS: {pair.public_key_b64}")  # noqa: T201


def _run_bootstrap_tenant(slug: str, name: str, owner_email: str, owner_name: str) -> None:
    from nexus.core.config import get_settings
    from nexus.core.container import database_only
    from nexus.core.logging import configure_logging, get_logger
    from nexus.core.security.passwords import PasswordService
    from nexus.modules.audit.service import AuditService
    from nexus.modules.identity.operator import OperatorResetError, bootstrap_tenant

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    log = get_logger("nexus.operator")
    login = _operator_login()

    async def run() -> None:
        async with database_only(settings) as db:
            result = await bootstrap_tenant(
                db=db,
                audit=AuditService(db),
                passwords=PasswordService(),
                slug=slug,
                name=name,
                owner_email=owner_email,
                owner_name=owner_name,
                password_provider=_prompt_new_password,  # only asked for a NEW owner account
                operator_login=login,
            )
        log.info(
            "operator_tenant_bootstrap",
            tenant_id=str(result.tenant_id),
            created=result.created,
            new_user=result.new_user,
        )
        verb = "Created" if result.created else "Already bootstrapped (nothing changed):"
        print(  # noqa: T201 - CLI output
            f"{verb} organization {result.slug} ({result.tenant_id}); "
            f"founding owner {result.owner_user_id}."
        )

    try:
        asyncio.run(run())
    except OperatorResetError as exc:
        raise SystemExit(f"refused: {exc}") from None
    except Exception as exc:
        log.error("operator_tenant_bootstrap_failed", error=type(exc).__name__)
        raise SystemExit("bootstrap failed; nothing was changed") from None


def _run_sessions_revoke_all(tenant: uuid.UUID, email: str | None, *, yes: bool) -> None:
    from nexus.core.config import get_settings
    from nexus.core.container import database_only
    from nexus.core.logging import configure_logging, get_logger
    from nexus.modules.audit.service import AuditService
    from nexus.modules.identity.operator import OperatorResetError, revoke_sessions_by_operator

    if email is None and not yes:
        raise SystemExit(
            "refusing: revoking every session in an organization needs --yes "
            "(or target one member with --email)"
        )
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    log = get_logger("nexus.operator")
    login = _operator_login()

    async def run() -> None:
        async with database_only(settings) as db:
            result = await revoke_sessions_by_operator(
                db=db, audit=AuditService(db), tenant_id=tenant, email=email, operator_login=login
            )
        log.info(
            "operator_sessions_revoked",
            tenant_id=str(result.tenant_id),
            scope="user" if result.user_id else "tenant",
            sessions_revoked=result.sessions_revoked,
        )
        target = f"user {result.user_id}" if result.user_id else "all members"
        print(  # noqa: T201 - CLI output
            f"Revoked {result.sessions_revoked} session(s) for {target} "
            f"in organization {result.tenant_id}."
        )

    try:
        asyncio.run(run())
    except OperatorResetError as exc:
        raise SystemExit(f"refused: {exc}") from None
    except Exception as exc:
        log.error("operator_sessions_revoke_failed", error=type(exc).__name__)
        raise SystemExit("session revocation failed; nothing was changed") from None


def _gateway_config_message(
    group: str, action: str, created_or_changed: bool, version_id: str, previous: str | None
) -> str:
    label = "catalog" if group == "catalog" else "platform budget"
    if action == "load":
        if not created_or_changed:
            return f"{label} {version_id} is already loaded (nothing changed)."
        return (
            f"Loaded {label} {version_id} (not active; run "
            f"`nexus {group} activate {version_id}` to use it)."
        )
    if not created_or_changed:
        return f"{label} {version_id} is already active (nothing changed)."
    return f"Activated {label} {version_id} (was {previous})."


def _validate_gateway_config(group: str, path: str) -> str:
    from pathlib import Path

    from nexus.modules.gateway.catalog import load_catalog_file
    from nexus.modules.gateway.platform_budget import load_platform_budget_file, usd

    if group == "catalog":
        catalog = load_catalog_file(Path(path))
        return (
            f"Valid catalog {catalog.version_id}: {len(catalog.deployments)} deployment(s), "
            f"aliases {sorted(catalog.aliases())}, checksum {catalog.checksum().hex()}."
        )
    budget = load_platform_budget_file(Path(path))
    return (
        f"Valid platform budget {budget.version_id}: daily {usd(budget.daily_limit_units)}, "
        f"monthly {usd(budget.monthly_limit_units)}."
    )


def _run_gateway_config(group: str, action: str, target: str) -> None:
    """Catalog and platform-budget configuration (M2 step 2, ADR-0020 D1).

    ``validate`` reads and checks a local file only (no database, no network). ``load`` inserts an
    immutable version and ``activate`` switches the active version (also the rollback path); both
    need migration credentials (``NEXUS_DATABASE_MIGRATION_URL``) and refuse any other role.
    """
    from pathlib import Path

    from nexus.core.config import MigrationSettings
    from nexus.core.logging import configure_logging, get_logger
    from nexus.core.migration_db import migration_connection
    from nexus.modules.gateway import config_store
    from nexus.modules.gateway.catalog import ConfigFileError, load_catalog_file
    from nexus.modules.gateway.platform_budget import load_platform_budget_file

    async def run(settings: MigrationSettings) -> str:
        async with migration_connection(settings) as conn:
            if action == "load":
                if group == "catalog":
                    loaded = await config_store.load_catalog(conn, load_catalog_file(Path(target)))
                else:
                    loaded = await config_store.load_platform_budget(
                        conn, load_platform_budget_file(Path(target))
                    )
                log.info("operator_config_loaded", kind=group, version_id=loaded.version_id,
                         created=loaded.created)  # fmt: skip
                return _gateway_config_message(group, action, loaded.created, loaded.version_id,
                                               None)  # fmt: skip
            if group == "catalog":
                result = await config_store.activate_catalog(conn, target)
            else:
                result = await config_store.activate_platform_budget(conn, target)
            log.info("operator_config_activated", kind=group, version_id=result.version_id,
                     previous=result.previous_version_id, changed=result.changed)  # fmt: skip
            return _gateway_config_message(group, action, result.changed, result.version_id,
                                           result.previous_version_id)  # fmt: skip

    try:
        if action == "validate":
            print(_validate_gateway_config(group, target))  # noqa: T201 - CLI output
            return
        settings = MigrationSettings()
        configure_logging(settings.log_level, settings.log_format)
        log = get_logger("nexus.operator")
        print(asyncio.run(run(settings)))  # noqa: T201 - CLI output
    except ConfigFileError as exc:
        problems = "\n".join(f"  - {p}" for p in exc.problems)
        raise SystemExit(f"refused: {exc.source} is invalid:\n{problems}") from None
    except config_store.OperatorConfigError as exc:
        raise SystemExit(f"refused: {exc}") from None


def _run_budgets_unfreeze(counter_key: str, tenant: uuid.UUID | None) -> None:
    """Unfreeze a budget counter with migration credentials (D6); audited by the database."""
    from nexus.core.config import MigrationSettings
    from nexus.core.logging import configure_logging, get_logger
    from nexus.core.migration_db import migration_connection
    from nexus.modules.gateway import config_store
    from nexus.modules.identity.operator import operator_actor_id

    settings = MigrationSettings()
    configure_logging(settings.log_level, settings.log_format)
    log = get_logger("nexus.operator")
    operator_id = operator_actor_id(_operator_login())

    async def run() -> str:
        async with migration_connection(settings) as conn:
            return await config_store.unfreeze_counter(
                conn, counter_key, tenant_id=tenant, operator_id=operator_id
            )

    try:
        outcome = asyncio.run(run())
    except config_store.OperatorConfigError as exc:
        raise SystemExit(f"refused: {exc}") from None
    log.info("operator_budget_unfreeze", counter_key=counter_key, outcome=outcome)
    if outcome == "unfrozen":
        print(f"Unfroze budget counter {counter_key}.")  # noqa: T201 - CLI output
    else:
        print(f"Budget counter {counter_key} was not frozen (nothing changed).")  # noqa: T201


def _add_gateway_parsers(sub: Any) -> None:
    """M2 step 2 operator commands: catalog, platform-budget, budgets unfreeze."""
    for group, noun in (("catalog", "model catalog"), ("platform-budget", "platform budget")):
        cfg = sub.add_parser(group, help=f"{noun.capitalize()} versions (migration credentials)")
        cfg_sub = cfg.add_subparsers(dest="config_command", required=True)
        cfg_sub.add_parser("validate", help=f"Check a {noun} file (offline)").add_argument("file")
        cfg_sub.add_parser("load", help=f"Load a {noun} file as a new version").add_argument("file")
        cfg_sub.add_parser(
            "activate", help=f"Activate a loaded {noun} version (also the rollback path)"
        ).add_argument("version_id")
    budgets = sub.add_parser("budgets", help="Budget counter administration")
    budgets_sub = budgets.add_subparsers(dest="budgets_command", required=True)
    unfreeze = budgets_sub.add_parser(
        "unfreeze", help="Unfreeze a frozen budget counter (migration credentials, audited)"
    )
    unfreeze.add_argument("--counter", required=True, help="Counter key, e.g. p:d:2026-11-23")
    unfreeze.add_argument(
        "--tenant", type=uuid.UUID, help="Organization id (required for tenant/key counters)"
    )


def _run_embedding_model(action: str, cache_dir: str) -> None:
    """``pull``: download and verify the approved model (needs network; the one-off Linux job).
    ``verify``: check an existing cache offline (sizes and SHA-256 digests only, no download)."""
    from pathlib import Path

    from nexus.modules.documents.embeddings import (
        BGE_SMALL_EN_V15,
        EmbeddingModelUnavailableError,
        pull_model,
        verify_model_files,
    )

    path = Path(cache_dir)
    if not path.is_absolute():
        sys.exit("--cache-dir must be an absolute path")
    try:
        snapshot = (
            pull_model(path) if action == "pull" else verify_model_files(BGE_SMALL_EN_V15, path)
        )
    except EmbeddingModelUnavailableError as exc:
        sys.exit(f"embedding model check failed: {exc}")
    files = ", ".join(sorted(BGE_SMALL_EN_V15.files))
    print(  # noqa: T201 - CLI output
        f"OK {BGE_SMALL_EN_V15.name} ({BGE_SMALL_EN_V15.dim} dimensions) revision "
        f"{BGE_SMALL_EN_V15.revision}: {files} verified in {snapshot}"
    )


def _add_key_parsers(sub: Any) -> None:
    keys = sub.add_parser("keys", help="Key tooling")
    keys_sub = keys.add_subparsers(dest="keys_command", required=True)
    gen = keys_sub.add_parser("generate-jwt", help="Print a new Ed25519 JWT signing key pair")
    gen.add_argument("--kid", help="Key id (default: random)")


def _add_embedding_parsers(sub: Any) -> None:
    emb = sub.add_parser("embedding-model", help="Local embedding model cache (G2.3)")
    emb_sub = emb.add_subparsers(dest="embedding_command", required=True)
    for action, text in (
        ("pull", "Download the approved model's pinned files and verify them (network)"),
        ("verify", "Verify the cached model files offline"),
    ):
        emb_sub.add_parser(action, help=text).add_argument("--cache-dir", required=True)


def _dispatch_gateway(args: argparse.Namespace) -> None:
    if args.role == "budgets":
        _run_budgets_unfreeze(args.counter, args.tenant)
        return
    target = args.file if args.config_command in {"validate", "load"} else args.version_id
    _run_gateway_config(args.role, args.config_command, target)


def _add_retention_parsers(sub: Any) -> None:
    """Milestone 4.1: retention, purge and legal holds."""
    ret = sub.add_parser("retention", help="Retention, purges and legal holds")
    ret_sub = ret.add_subparsers(dest="retention_command", required=True)
    ret_sub.add_parser("status", help="Scheduled and due purges per organization (no changes)")
    sweep = ret_sub.add_parser("sweep", help="Run one retention sweep now (purge credentials)")
    sweep.add_argument("--tenant", type=uuid.UUID, help="Only this organization")
    ret_sub.add_parser("flush-ledger", help="Write queued deletion events to the ledger bucket")
    replay = ret_sub.add_parser(
        "replay", help="After a restore, before traffic: re-apply the deletion ledger, then sweep"
    )
    replay.add_argument(
        "--since",
        type=datetime.fromisoformat,
        help="Only events at/after this time (the backup's time, ISO 8601)",
    )
    erase = ret_sub.add_parser("erase-user", help="Pseudonymise a user removed from every org")
    erase.add_argument("--user-id", required=True, type=uuid.UUID)
    erase.add_argument("--yes", action="store_true", help="Confirm (irreversible)")
    hold = ret_sub.add_parser("hold", help="Legal holds (migration credentials)")
    hold_sub = hold.add_subparsers(dest="hold_command", required=True)
    place = hold_sub.add_parser("place", help="Suspend purges in a scope")
    place.add_argument("--tenant", required=True, type=uuid.UUID)
    place.add_argument("--scope", required=True, choices=("tenant", "document", "user"))
    place.add_argument("--document", type=uuid.UUID)
    place.add_argument("--user", type=uuid.UUID)
    place.add_argument("--reason", required=True)
    release = hold_sub.add_parser("release", help="Release a hold (final)")
    release.add_argument("--id", required=True, type=uuid.UUID)
    release.add_argument("--reason", required=True)
    listing = hold_sub.add_parser("list", help="List holds")
    listing.add_argument("--tenant", type=uuid.UUID)
    listing.add_argument("--all", action="store_true", help="Include released holds")


def _run_retention(args: argparse.Namespace) -> None:
    from nexus.core.config import MigrationSettings, get_settings
    from nexus.core.logging import configure_logging
    from nexus.modules.retention.erasure import ErasureRefusedError
    from nexus.modules.retention.holds import LegalHoldError
    from nexus.modules.retention.operations import run_hold_command, run_purge_command

    operator = _operator_login()
    try:
        if args.retention_command == "hold":
            migration = MigrationSettings()
            configure_logging(migration.log_level, migration.log_format)
            out = asyncio.run(run_hold_command(
                args.hold_command, migration, operator=operator,
                tenant=getattr(args, "tenant", None), scope=getattr(args, "scope", None),
                document=getattr(args, "document", None), user=getattr(args, "user", None),
                reason=getattr(args, "reason", None), hold_id=getattr(args, "id", None),
                include_released=getattr(args, "all", False),
            ))  # fmt: skip
        else:
            if args.retention_command == "erase-user" and not args.yes:
                raise SystemExit("refused: erasure is irreversible; re-run with --yes")
            settings = get_settings()
            configure_logging(settings.log_level, settings.log_format)
            out = asyncio.run(run_purge_command(
                args.retention_command, settings, operator=operator,
                tenant=getattr(args, "tenant", None), since=getattr(args, "since", None),
                user=getattr(args, "user_id", None),
            ))  # fmt: skip
    except (ErasureRefusedError, LegalHoldError) as exc:
        raise SystemExit(f"refused: {exc}") from None
    print(out)  # noqa: T201 - CLI output


def _run_schedule_status() -> None:
    """Milestone 5: the durable schedule, read-only (jobs, active run, last outcome, counts)."""
    import json

    from nexus.core.config import get_settings
    from nexus.core.container import Container
    from nexus.modules.dispatch.schedule import Scheduler

    async def status() -> list[dict[str, Any]]:
        container = await Container.create(get_settings())
        try:
            return await Scheduler(container.db, owner="cli", dispatch_lease=120).status()
        finally:
            await container.aclose()

    print(json.dumps(asyncio.run(status()), default=str, indent=2))  # noqa: T201 - CLI output


def main(argv: Sequence[str] | None = None) -> None:  # noqa: PLR0915 - one parser per command
    parser = argparse.ArgumentParser(prog="nexus", description="Nexus AI process entrypoint")
    sub = parser.add_subparsers(dest="role", required=True)
    sub.add_parser("api", help="Run the HTTP API")
    sub.add_parser("worker", help="Run a Celery worker (extra args are passed to Celery)")
    sub.add_parser("beat", help="Run the Celery beat scheduler (singleton)")
    mig = sub.add_parser("migrate", help="Apply database migrations (one-off job)")
    mig.add_argument("--revision", default="head")
    mig.add_argument("--config", default="alembic.ini", help="Path to alembic.ini")
    users = sub.add_parser("users", help="Operator user administration")
    users_sub = users.add_subparsers(dest="users_command", required=True)
    reset = users_sub.add_parser(
        "reset-password",
        help="Set a user's password (prompted, never an argument) and revoke all their sessions",
    )
    reset.add_argument("--email", required=True, help="The user's email address")
    reset.add_argument(
        "--tenant",
        required=True,
        help="Slug or id of an organization where the user is an active member",
    )
    boot = sub.add_parser(
        "bootstrap-tenant",
        help="Create an organization and its founding owner (password prompted for new accounts)",
    )
    boot.add_argument("--slug", required=True)
    boot.add_argument("--name", required=True, help="Organization display name")
    boot.add_argument("--owner-email", required=True)
    boot.add_argument("--owner-name", default="", help="Full name for a NEW owner account")
    sessions = sub.add_parser("sessions", help="Operator session administration")
    sessions_sub = sessions.add_subparsers(dest="sessions_command", required=True)
    revoke = sessions_sub.add_parser(
        "revoke-all", help="Revoke active sessions in one organization (all, or one member)"
    )
    revoke.add_argument("--tenant", required=True, type=uuid.UUID, help="Organization id")
    revoke.add_argument("--email", help="Only this member's sessions")
    revoke.add_argument("--yes", action="store_true", help="Confirm revoking EVERY session")
    _add_key_parsers(sub)
    _add_gateway_parsers(sub)
    _add_embedding_parsers(sub)
    _add_retention_parsers(sub)
    schedule = sub.add_parser("schedule", help="The durable schedule (Milestone 5)")
    schedule_sub = schedule.add_subparsers(dest="schedule_command", required=True)
    schedule_sub.add_parser("status", help="Jobs, active runs and recent outcomes (no changes)")

    args, extra = parser.parse_known_args(argv)
    if extra and args.role not in {"worker", "beat"}:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")

    match args.role:
        case "api":
            _run_api()
        case "worker" | "beat":
            _run_celery(args.role, extra)
        case "migrate":
            _run_migrate(args.revision, args.config)
        case "users":
            _run_users_reset_password(args.email, args.tenant)
        case "bootstrap-tenant":
            _run_bootstrap_tenant(args.slug, args.name, args.owner_email, args.owner_name)
        case "sessions":
            _run_sessions_revoke_all(args.tenant, args.email, yes=args.yes)
        case "keys":
            _run_keys_generate_jwt(args.kid)
        case "catalog" | "platform-budget" | "budgets":
            _dispatch_gateway(args)
        case "embedding-model":
            _run_embedding_model(args.embedding_command, args.cache_dir)
        case "retention":
            _run_retention(args)
        case "schedule":
            _run_schedule_status()


if __name__ == "__main__":  # pragma: no cover
    main()
