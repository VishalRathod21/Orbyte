"""Single entrypoint for every process role in the one backend image.

nexus api                # FastAPI via uvicorn
nexus worker [args...]   # Celery worker (extra args passed to celery)
nexus beat [args...]     # Celery beat (run exactly ONE instance)
nexus migrate [--revision head] [--config alembic.ini]   # one-off migration job
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence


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


def _run_celery(role: str, extra: Sequence[str]) -> None:
    from nexus.core.config import get_settings
    from nexus.worker import get_celery_app

    settings = get_settings()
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


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="nexus", description="Nexus AI process entrypoint")
    sub = parser.add_subparsers(dest="role", required=True)
    sub.add_parser("api", help="Run the HTTP API")
    sub.add_parser("worker", help="Run a Celery worker (extra args are passed to Celery)")
    sub.add_parser("beat", help="Run the Celery beat scheduler (singleton)")
    mig = sub.add_parser("migrate", help="Apply database migrations (one-off job)")
    mig.add_argument("--revision", default="head")
    mig.add_argument("--config", default="alembic.ini", help="Path to alembic.ini")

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


if __name__ == "__main__":  # pragma: no cover
    main()
