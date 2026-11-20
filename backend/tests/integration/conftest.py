"""Real-infrastructure fixtures via Testcontainers (Postgres+pgvector, Redis, RabbitMQ, SeaweedFS).

Containers are session-scoped and started lazily: a test only pays for the services it uses.
Image versions match deploy/compose/docker-compose.yml.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from testcontainers.core.container import DockerContainer
from testcontainers.postgres import PostgresContainer
from testcontainers.rabbitmq import RabbitMqContainer
from testcontainers.redis import RedisContainer

from nexus.core.config import Settings
from tests.conftest import build_settings

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "backend"
BOOTSTRAP_SQL = REPO_ROOT / "deploy" / "postgres" / "bootstrap.sql"

POSTGRES_IMAGE = "pgvector/pgvector:0.8.0-pg16"
REDIS_IMAGE = "redis:7.4-alpine"
RABBITMQ_IMAGE = "rabbitmq:4.0-management-alpine"
SEAWEEDFS_IMAGE = "chrislusf/seaweedfs:4.50"

# Ryuk (the reaper sidecar) is unreliable on some Docker Desktop setups; containers are stopped
# explicitly by the fixtures below anyway.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


# ------------------------------------------------------------------------------- PostgreSQL


@dataclass(frozen=True)
class PostgresInfo:
    host: str
    port: int
    db: str
    superuser_password: str
    owner_password: str
    app_password: str

    def url(self, role: str, password: str, driver: str = "postgresql+asyncpg") -> str:
        return f"{driver}://{role}:{password}@{self.host}:{self.port}/{self.db}"

    @property
    def superuser_dsn(self) -> str:
        return self.url("postgres", self.superuser_password, driver="postgresql")

    @property
    def owner_url(self) -> str:
        return self.url("nexus_owner", self.owner_password)

    @property
    def app_url(self) -> str:
        return self.url("nexus_app", self.app_password)

    def dsn(self, role: str, password: str) -> str:
        return self.url(role, password, driver="postgresql")


async def run_bootstrap(info: PostgresInfo) -> None:
    conn = await asyncpg.connect(
        info.superuser_dsn,
        server_settings={
            "nexus.owner_password": info.owner_password,
            "nexus.app_password": info.app_password,
        },
    )
    try:
        await conn.execute(BOOTSTRAP_SQL.read_text(encoding="utf-8"))
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def postgres() -> Iterator[PostgresInfo]:
    superuser_pw = secrets.token_urlsafe(16)
    container = PostgresContainer(
        POSTGRES_IMAGE, username="postgres", password=superuser_pw, dbname="nexus", driver=None
    )
    with container:
        info = PostgresInfo(
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(5432)),
            db="nexus",
            superuser_password=superuser_pw,
            owner_password=secrets.token_urlsafe(16),
            app_password=secrets.token_urlsafe(16),
        )
        asyncio.run(run_bootstrap(info))
        yield info


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = database_url
    return cfg


@pytest.fixture(scope="session")
def migrated_postgres(postgres: PostgresInfo) -> PostgresInfo:
    command.upgrade(alembic_config(postgres.owner_url), "head")
    return postgres


# ------------------------------------------------------------------------------- Redis / RabbitMQ


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer(REDIS_IMAGE) as container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6379)
        yield f"redis://{host}:{port}"


@pytest.fixture(scope="session")
def rabbitmq_url() -> Iterator[str]:
    password = secrets.token_urlsafe(12)
    with RabbitMqContainer(RABBITMQ_IMAGE, username="nexus", password=password) as container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5672)
        yield f"amqp://nexus:{password}@{host}:{port}//"


# ------------------------------------------------------------------------------- SeaweedFS (S3)


@dataclass(frozen=True)
class S3Info:
    endpoint_url: str
    bucket: str
    app_access_key: str
    app_secret_key: str
    admin_access_key: str
    admin_secret_key: str


def _s3_identities(bucket: str, creds: dict[str, str]) -> dict[str, Any]:
    scoped = [f"{action}:{bucket}" for action in ("Read", "Write", "List", "Tagging")]
    return {
        "identities": [
            {
                "name": "admin",
                "credentials": [
                    {"accessKey": creds["admin_access"], "secretKey": creds["admin_secret"]}
                ],
                "actions": ["Admin", "Read", "Write", "List", "Tagging"],
            },
            {
                "name": "nexus-app",
                "credentials": [
                    {"accessKey": creds["app_access"], "secretKey": creds["app_secret"]}
                ],
                "actions": scoped,
            },
        ]
    }


def _wait_for_port_mapping(container: DockerContainer, port: int, timeout: float = 30) -> int:
    """Docker Desktop publishes host port mappings shortly *after* the container starts; querying
    immediately raises. Poll until the mapping exists."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return int(container.get_exposed_port(port))
        except ConnectionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.25)


def _wait_for_http_ok(url: str, timeout: float = 90) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - local test URL
                if resp.status == 200:
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"{url} not healthy after {timeout}s")
        time.sleep(0.5)


@pytest.fixture(scope="session")
def s3() -> Iterator[S3Info]:
    import boto3
    from botocore.config import Config as BotoConfig

    bucket = "nexus-test"
    creds = {
        "admin_access": "admin" + secrets.token_hex(4),
        "admin_secret": secrets.token_urlsafe(24),
        "app_access": "app" + secrets.token_hex(4),
        "app_secret": secrets.token_urlsafe(24),
    }
    with tempfile.TemporaryDirectory() as cfg_dir:
        (Path(cfg_dir) / "s3.json").write_text(json.dumps(_s3_identities(bucket, creds)))
        container = (
            DockerContainer(SEAWEEDFS_IMAGE)
            .with_command(
                "server -dir=/data -s3 -s3.port=8333 -s3.config=/cfg/s3.json "
                "-master.volumeSizeLimitMB=64 -volume.max=0"
            )
            .with_volume_mapping(cfg_dir, "/cfg", "ro")
            .with_exposed_ports(8333)
        )
        with container:
            port = _wait_for_port_mapping(container, 8333)
            endpoint = f"http://{container.get_container_host_ip()}:{port}"
            _wait_for_http_ok(f"{endpoint}/healthz")
            admin = boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=creds["admin_access"],
                aws_secret_access_key=creds["admin_secret"],
                region_name="us-east-1",
                config=BotoConfig(s3={"addressing_style": "path"}, signature_version="s3v4"),
            )
            admin.create_bucket(Bucket=bucket)
            yield S3Info(
                endpoint_url=endpoint,
                bucket=bucket,
                app_access_key=creds["app_access"],
                app_secret_key=creds["app_secret"],
                admin_access_key=creds["admin_access"],
                admin_secret_key=creds["admin_secret"],
            )


def s3_settings(info: S3Info, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "s3_endpoint_url": info.endpoint_url,
        "s3_bucket": info.bucket,
        "s3_access_key_id": info.app_access_key,
        "s3_secret_access_key": info.app_secret_key,
    }
    return build_settings(**{**values, **overrides})
