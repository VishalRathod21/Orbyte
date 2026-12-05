"""The cloud demo's deployment files stay in step with the files they are derived from."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STANDARD = REPO / "deploy" / "docker" / "backend.Dockerfile"
CLOUD = REPO / "deploy" / "cloud-demo" / "api.Dockerfile"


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
