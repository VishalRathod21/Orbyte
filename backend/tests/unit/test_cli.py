from __future__ import annotations

from unittest import mock

import pytest

from nexus import cli


def test_api_role_dispatch() -> None:
    with mock.patch.object(cli, "_run_api") as run:
        cli.main(["api"])
    run.assert_called_once_with()


def test_worker_role_passes_extra_args_to_celery() -> None:
    with mock.patch.object(cli, "_run_celery") as run:
        cli.main(["worker", "-Q", "default,ingest", "--concurrency=2"])
    run.assert_called_once_with("worker", ["-Q", "default,ingest", "--concurrency=2"])


def test_migrate_defaults() -> None:
    with mock.patch.object(cli, "_run_migrate") as run:
        cli.main(["migrate"])
    run.assert_called_once_with("head", "alembic.ini")


def test_migrate_rejects_unknown_args() -> None:
    with pytest.raises(SystemExit):
        cli.main(["migrate", "--bogus"])


def test_role_is_required() -> None:
    with pytest.raises(SystemExit):
        cli.main([])
