"""Real-infrastructure fixtures via Testcontainers (Postgres+pgvector, Redis, RabbitMQ, SeaweedFS).

Containers are session-scoped and started lazily: a test only pays for the services it uses.
Image versions match deploy/compose/docker-compose.yml.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import tempfile
import time
import urllib.request
import warnings
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from alembic import command
from alembic.config import Config
from qdrant_client import QdrantClient
from testcontainers.core.container import DockerContainer
from testcontainers.postgres import PostgresContainer
from testcontainers.rabbitmq import RabbitMqContainer
from testcontainers.redis import RedisContainer

from nexus.core.config import Settings
from nexus.core.db import create_engine
from nexus.core.tenancy import TenantDatabase
from tests.conftest import build_settings

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "backend"
BOOTSTRAP_SQL = REPO_ROOT / "deploy" / "postgres" / "bootstrap.sql"

POSTGRES_IMAGE = "pgvector/pgvector:0.8.0-pg16"
REDIS_IMAGE = "redis:7.4-alpine"
RABBITMQ_IMAGE = "rabbitmq:4.0-management-alpine"
SEAWEEDFS_IMAGE = "chrislusf/seaweedfs:4.50"
COMPOSE_FILE = REPO_ROOT / "deploy" / "compose" / "docker-compose.yml"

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
    # Milestone 4.1: the retention worker's login role (nexus_purge).
    purge_password: str = ""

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

    @property
    def purge_url(self) -> str:
        return self.url("nexus_purge", self.purge_password)

    def dsn(self, role: str, password: str) -> str:
        return self.url(role, password, driver="postgresql")


async def run_bootstrap(info: PostgresInfo) -> None:
    conn = await asyncpg.connect(
        info.superuser_dsn,
        server_settings={
            "nexus.owner_password": info.owner_password,
            "nexus.app_password": info.app_password,
            **({"nexus.purge_password": info.purge_password} if info.purge_password else {}),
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
            purge_password=secrets.token_urlsafe(24),
        )
        asyncio.run(run_bootstrap(info))
        yield info


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = database_url
    return cfg


async def allow_retention_downgrade(info: PostgresInfo, allow: bool = True) -> None:
    """Milestone 4.1: migration 0028 refuses to downgrade while purge records exist (they are what
    a restore needs). Tests that downgrade the SHARED database past 0028 to exercise older
    migrations (after the retention tests have purged) set the explicit operator override for that
    database, and reset it afterwards. The guard itself is tested on its own database."""
    conn = await asyncpg.connect(info.superuser_dsn)
    try:
        if allow:
            await conn.execute(f"ALTER DATABASE {info.db} SET nexus.retention_downgrade = 'allow'")
        else:
            await conn.execute(f"ALTER DATABASE {info.db} RESET nexus.retention_downgrade")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def migrated_postgres(postgres: PostgresInfo) -> PostgresInfo:
    command.upgrade(alembic_config(postgres.owner_url), "head")
    return postgres


@pytest.fixture
async def app_db(migrated_postgres: PostgresInfo) -> AsyncIterator[TenantDatabase]:
    """The runtime gateway exactly as the app uses it: nexus_app role + scoped/preauth sessions."""
    engine = create_engine(build_settings(database_url=migrated_postgres.app_url))
    try:
        yield TenantDatabase(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def owner_conn(migrated_postgres: PostgresInfo) -> AsyncIterator[asyncpg.Connection]:
    """Migration-role connection for catalog checks and owner-only setup (like a migration)."""
    pg = migrated_postgres
    conn = await asyncpg.connect(pg.dsn("nexus_owner", pg.owner_password))
    try:
        yield conn
    finally:
        await conn.close()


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
    # Milestone 4.1 closure: the deletion ledger's own bucket and identity (scoped to it only).
    ledger_bucket: str = ""
    ledger_access_key: str = ""
    ledger_secret_key: str = ""


LEDGER_BUCKET = "nexus-test-ledger"


def _s3_identities(bucket: str, creds: dict[str, str]) -> dict[str, Any]:
    scoped = [f"{action}:{bucket}" for action in ("Read", "Write", "List", "Tagging")]
    ledger = [f"{action}:{LEDGER_BUCKET}" for action in ("Read", "Write", "List")]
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
            {
                "name": "nexus-ledger",
                "credentials": [
                    {"accessKey": creds["ledger_access"], "secretKey": creds["ledger_secret"]}
                ],
                "actions": ledger,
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
        "ledger_access": "ledger" + secrets.token_hex(4),
        "ledger_secret": secrets.token_urlsafe(24),
    }
    with tempfile.TemporaryDirectory() as cfg_dir:
        (Path(cfg_dir) / "s3.json").write_text(json.dumps(_s3_identities(bucket, creds)))
        # The SeaweedFS image drops to uid 1000 and must read this file through the bind mount.
        # TemporaryDirectory is 0700 for the user running the tests, so on Linux (the CI runner is
        # uid 1001) the server exits with "permission denied" and never becomes healthy. Docker
        # Desktop ignores these modes, which hid it locally. Only throw-away test credentials.
        os.chmod(cfg_dir, 0o755)  # noqa: S103 - test-only directory read by the container user
        os.chmod(Path(cfg_dir) / "s3.json", 0o644)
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
            admin.create_bucket(Bucket=LEDGER_BUCKET)
            yield S3Info(
                endpoint_url=endpoint,
                bucket=bucket,
                app_access_key=creds["app_access"],
                app_secret_key=creds["app_secret"],
                admin_access_key=creds["admin_access"],
                admin_secret_key=creds["admin_secret"],
                ledger_bucket=LEDGER_BUCKET,
                ledger_access_key=creds["ledger_access"],
                ledger_secret_key=creds["ledger_secret"],
            )


def s3_settings(info: S3Info, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "s3_endpoint_url": info.endpoint_url,
        "s3_bucket": info.bucket,
        "s3_access_key_id": info.app_access_key,
        "s3_secret_access_key": info.app_secret_key,
    }
    return build_settings(**{**values, **overrides})


# ------------------------------------------------------------------------------- Qdrant (P0a)


def compose_qdrant_image() -> str:
    """The Compose file is the single source of truth for the pinned Qdrant image (ADR-0022)."""
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    match = re.search(r"^\s+image:\s*(qdrant/qdrant:\S+)\s*$", text, re.MULTILINE)
    assert match, "qdrant image not found in docker-compose.yml"
    return match.group(1)


@dataclass(frozen=True)
class QdrantServer:
    url: str
    admin_key: str
    read_only_key: str
    container: DockerContainer

    def http(self, key: str | None) -> httpx.Client:
        headers = {"api-key": key} if key is not None else {}
        return httpx.Client(base_url=self.url, headers=headers, timeout=15)

    def client(self, key: str) -> QdrantClient:
        with warnings.catch_warnings():  # plain HTTP to a local test container
            warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
            # 30 s: under full-suite load on Docker Desktop, collection creation exceeded the
            # client's default timeout once (a test-harness timeout, not a server error).
            return QdrantClient(
                url=self.url, api_key=key, prefer_grpc=False, check_compatibility=False, timeout=30
            )

    def exec(self, *cmd: str) -> tuple[int, str]:
        result = self.container.get_wrapped_container().exec_run(list(cmd))
        return result.exit_code, result.output.decode().strip()


def _wait_until_serving(url: str, key: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if httpx.get(f"{url}/collections", headers={"api-key": key}, timeout=2).is_success:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("qdrant not serving")
        time.sleep(0.5)


@pytest.fixture(scope="session")
def qdrant() -> Iterator[QdrantServer]:
    """The pinned image, hardened exactly as in Compose: uid 1000, read-only root filesystem,
    tmpfs /tmp, all capabilities dropped, no-new-privileges, fresh named volumes."""
    admin_key, read_only_key = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    suffix = secrets.token_hex(4)
    storage, snapshots = f"nexus-test-qdrant-storage-{suffix}", f"nexus-test-qdrant-snaps-{suffix}"
    container = (
        DockerContainer(compose_qdrant_image())
        .with_env("QDRANT__SERVICE__API_KEY", admin_key)
        .with_env("QDRANT__SERVICE__READ_ONLY_API_KEY", read_only_key)
        .with_env("QDRANT__TELEMETRY_DISABLED", "true")
        .with_env("QDRANT_INIT_FILE_PATH", "/tmp/.qdrant-initialized")  # noqa: S108 - container tmpfs
        .with_exposed_ports(6333)
        .with_volume_mapping(storage, "/qdrant/storage", "rw")
        .with_volume_mapping(snapshots, "/qdrant/snapshots", "rw")
        .with_kwargs(
            read_only=True,
            tmpfs={"/tmp": ""},  # noqa: S108 - container tmpfs
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
        )
    )
    docker = container.get_docker_client().client
    try:
        with container:
            port = _wait_for_port_mapping(container, 6333)
            url = f"http://{container.get_container_host_ip()}:{port}"
            _wait_until_serving(url, admin_key)
            yield QdrantServer(url, admin_key, read_only_key, container)
    finally:
        for name in (storage, snapshots):
            with contextlib.suppress(Exception):  # best-effort cleanup of a test volume
                docker.volumes.get(name).remove(force=True)


def qdrant_settings(server: QdrantServer, access: str, **overrides: Any) -> dict[str, Any]:
    """Settings values for a process holding the key that matches `access`."""
    key = server.admin_key if access == "admin" else server.read_only_key
    return {"qdrant_url": server.url, "qdrant_api_key": key, "qdrant_access": access, **overrides}
