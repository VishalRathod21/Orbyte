"""The cloud demo's deployment files stay in step with the files they are derived from."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STANDARD = REPO / "deploy" / "docker" / "backend.Dockerfile"
CLOUD = REPO / "deploy" / "cloud-demo" / "api.Dockerfile"
ROOT_DOCKERFILE = REPO / "Dockerfile"


def test_the_cloud_api_image_is_the_standard_image_plus_additions() -> None:
    """Everything the standard Dockerfile does before it sets the user is in the cloud demo's
    Dockerfile, byte for byte: a fix to one (a security update, a dependency step) cannot be
    forgotten in the other."""
    standard = STANDARD.read_text(encoding="utf-8")
    cloud = CLOUD.read_text(encoding="utf-8")
    shared = standard[
        standard.index("ARG PYTHON_IMAGE=") : standard.index("# Non-root; compatible with")
    ]
    assert len(shared) > 2000
    assert shared in cloud
    after = cloud[cloud.index(shared) + len(shared) :]
    assert after.startswith("# ----------------------------------------------------------------")
    assert "end of the shared part" in after.splitlines()[0]
    # Still unprivileged, and nothing is fetched when the container runs.
    assert "USER 10001:10001" in after
    assert "USER root" not in after
    assert "HF_HUB_OFFLINE=1" in after


def test_the_managed_bootstrap_creates_the_same_roles_as_the_standard_one() -> None:
    standard = (REPO / "deploy" / "postgres" / "bootstrap.sql").read_text(encoding="utf-8")
    managed = (REPO / "deploy" / "postgres" / "bootstrap-managed.sql").read_text(encoding="utf-8")
    roles = ["nexus_owner", "nexus_app", "nexus_recon", "nexus_ledger", "nexus_retention",
             "nexus_purge", "nexus_dispatch"]  # fmt: skip
    for role in roles:
        assert f"CREATE ROLE {role} " in standard, role
        assert f"CREATE ROLE {role} " in managed, role
    # Every per-role guard rail and membership of the standard script is in the managed one.
    for line in standard.splitlines():
        text = line.strip()
        if text.startswith("ALTER ROLE nexus_") and " SET " in text:
            assert text in managed, text
        if text.startswith("GRANT nexus_") and "TO nexus_owner" in text:
            assert text in managed, text
        if text.startswith("GRANT USAGE ON SCHEMA public"):
            assert text in managed, text
    # It must not set default privileges before the transfer (they would widen every object).
    assert "ALTER DEFAULT PRIVILEGES" not in managed.replace("-- bootstrap.sql sets", "")
    assert "NOSUPERUSER" not in "\n".join(
        line for line in managed.splitlines() if not line.lstrip().startswith("--")
    )


def test_the_shard_manifest_is_valid_toml_with_eight_shards() -> None:
    manifest = REPO / "backend" / "tests" / "integration" / "ci_shards.toml"
    shards = tomllib.loads(manifest.read_text(encoding="utf-8"))["shards"]
    assert sorted(shards) == [str(n) for n in range(1, 9)]


def test_the_licence_documents_in_the_build_contexts_are_the_repository_ones() -> None:
    """The images copy LICENSE and NOTICE from their build contexts (backend/, frontend/). Those
    copies must be the repository's documents, byte for byte, and every image must take them."""
    for name in ("LICENSE", "NOTICE"):
        original = (REPO / name).read_bytes()
        assert (REPO / "backend" / name).read_bytes() == original, name
        assert (REPO / "frontend" / name).read_bytes() == original, name
    web = REPO / "deploy" / "docker" / "web.Dockerfile"
    for dockerfile in (STANDARD, CLOUD, web):
        text = dockerfile.read_text(encoding="utf-8")
        assert "COPY --chmod=0444 LICENSE NOTICE /usr/share/doc/orbyte/" in text, dockerfile.name
        assert 'org.opencontainers.image.licenses="Apache-2.0"' in text, dockerfile.name


def test_the_cloud_image_verifies_the_database_certificate_and_nothing_else_changes() -> None:
    """PostgreSQL TLS in the cloud demo: full verification against the image's public roots,
    enforced by the start script, with no private authority baked in. The standard image, which
    talks to its database on a private network, is not touched."""
    standard = STANDARD.read_text(encoding="utf-8")
    cloud = CLOUD.read_text(encoding="utf-8")
    stage = cloud[cloud.index("FROM runtime AS cloud-demo") :]

    assert "ENV PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt\n" in stage
    # The build itself checks that the package and a real bundle are there.
    assert "ca-certificates | grep -q '^install ok installed$'" in stage
    assert "grep -c 'BEGIN CERTIFICATE' \"$PGSSLROOTCERT\"" in stage
    # The roots come from the base image's package: nothing is copied in or downloaded.
    for line in stage.splitlines():
        if line.startswith(("COPY", "ADD")):
            assert not any(word in line for word in (".crt", ".pem", ".cer", "tls", "certs")), line
    assert "update-ca-certificates" not in stage
    assert "BEGIN CERTIFICATE-----\n" not in cloud

    script = stage[stage.index("#!/bin/sh") : stage.index("\nSCRIPT\n")]
    assert script.index("ssl=verify-full") < script.index("exec nexus api")
    assert script.index("PGSSLROOTCERT") < script.index("exec nexus api")
    assert "exit 78" in script
    for weaker in ("ssl=require", "verify-ca", "ssl=prefer", "sslmode=require"):
        assert weaker not in script, weaker  # no accepted alternative is spelled out anywhere
    # The script names settings; it never echoes the address.
    messages = [line.split('refuse "', 1)[1] for line in script.splitlines() if 'refuse "' in line]
    assert len(messages) >= 5
    for message in messages:
        assert "$" not in message, message  # fixed text: no variable is expanded into it
    echoes = [line for line in script.splitlines() if line.strip().startswith("echo")]
    assert echoes == ['    echo "orbyte-cloud-api: refusing to start: $1" >&2']

    # Unchanged elsewhere: the standard image and the shared part know nothing of this.
    assert "PGSSLROOTCERT" not in standard
    assert "verify-full" not in standard
    shared = standard[
        standard.index("ARG PYTHON_IMAGE=") : standard.index("# Non-root; compatible with")
    ]
    assert "PGSSL" not in shared


def test_the_root_dockerfile_mirrors_the_cloud_api_image() -> None:
    """The repository-root Dockerfile uses context `.` (default for manual Render services) and
    must stay identical to deploy/cloud-demo/api.Dockerfile except for its backend/ COPY prefix."""
    cloud = CLOUD.read_text(encoding="utf-8")
    root = ROOT_DOCKERFILE.read_text(encoding="utf-8")
    normalized = (
        root.replace(
            "# Root-context mirror of deploy/cloud-demo/api.Dockerfile (context: .).\n"
            "# Kept in sync with deploy/cloud-demo/api.Dockerfile by test_cloud_demo_files.py.",
            "# Build context: ./backend   "
            "(docker build -f deploy/cloud-demo/api.Dockerfile backend)",
        )
        .replace(
            "COPY backend/pyproject.toml backend/uv.lock backend/README.md ./",
            "COPY pyproject.toml uv.lock README.md ./",
        )
        .replace("COPY backend/src ./src", "COPY src ./src")
        .replace("COPY backend/alembic.ini ./", "COPY alembic.ini ./")
        .replace("COPY backend/migrations ./migrations", "COPY migrations ./migrations")
        .replace(
            "COPY --chmod=0444 backend/LICENSE backend/NOTICE /usr/share/doc/orbyte/",
            "COPY --chmod=0444 LICENSE NOTICE /usr/share/doc/orbyte/",
        )
    )
    assert normalized == cloud


def test_no_shipped_profile_other_than_the_cloud_demo_sets_database_tls() -> None:
    """Local development and the self-hosted Compose profiles reach PostgreSQL on a private
    Docker network and are not changed by the cloud demo's TLS rule."""
    compose = REPO / "deploy" / "compose"
    for name in ("docker-compose.yml", "docker-compose.prod.yml"):
        text = (compose / name).read_text(encoding="utf-8")
        assert "PGSSLROOTCERT" not in text, name
        assert "ssl=verify-full" not in text, name
    engine = (REPO / "backend" / "src" / "nexus" / "core" / "db.py").read_text(encoding="utf-8")
    assert "ssl" not in engine.lower()  # the engine adds no TLS setting of its own: the URL decides
