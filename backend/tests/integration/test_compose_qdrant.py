"""The rendered Compose configuration (P0a, ADR-0022: C1-C6; G2.3, ADR-0026: C7-C10).

Renders ``docker compose config`` with a throwaway env file generated from .env.example, exactly
as CI does. Needs only the Docker CLI (no containers are started); skipped without it.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO_ROOT / "deploy" / "compose" / "docker-compose.yml"
CI_FILE = REPO_ROOT / ".github" / "workflows" / "ci.yml"
QDRANT_REF = (
    "qdrant/qdrant:v1.20.2-unprivileged"
    "@sha256:f60765106f26981dabc593d88fe4d0c8138893442c7c59d62257390891b65277"
)
EXISTING = ("postgres", "redis", "rabbitmq", "seaweedfs", "seaweedfs-init", "migrate", "beat")
QDRANT_ENV = {"NEXUS_QDRANT_URL", "NEXUS_QDRANT_API_KEY", "NEXUS_QDRANT_ACCESS"}
EMBEDDING_ENV = {
    "NEXUS_EMBEDDING_PROVIDER": "fastembed",
    "NEXUS_EMBEDDING_CACHE_DIR": "/models/fastembed",
    "NEXUS_EMBEDDING_THREADS": "4",  # G3.5 C: the default unless set on the host
    "HF_HUB_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
}
MODEL_VOLUME_RO = {
    "type": "volume", "source": "embedding_models", "target": "/models", "read_only": True,
}  # fmt: skip

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI not installed")


def _env_values() -> dict[str, str]:
    spec = importlib.util.spec_from_file_location(
        "generate_env", REPO_ROOT / "scripts" / "generate_env.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rendered = module.render((REPO_ROOT / ".env.example").read_text(encoding="utf-8"))
    return {k: line.partition("=")[2] for k, line in rendered if k}


def _render(
    env_file: Path, profile: str = "app", extra: tuple[Path, ...] = ()
) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    assert docker is not None
    files = [arg for f in (COMPOSE_FILE, *extra) for arg in ("-f", str(f))]
    argv = [docker, "compose", *files, "--env-file", str(env_file)]
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [*argv, "--profile", profile, "config", "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _write_env(path: Path, values: dict[str, str]) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def env_values() -> dict[str, str]:
    return _env_values()


@pytest.fixture(scope="module")
def config(env_values: dict[str, str], tmp_path_factory: pytest.TempPathFactory) -> Any:
    env_file = _write_env(tmp_path_factory.mktemp("compose") / "test.env", env_values)
    result = _render(env_file)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def models_config(env_values: dict[str, str], tmp_path_factory: pytest.TempPathFactory) -> Any:
    env_file = _write_env(tmp_path_factory.mktemp("compose") / "test.env", env_values)
    result = _render(env_file, profile="models")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _service(config: Any, name: str) -> dict[str, Any]:
    return dict(config["services"][name])


# ------------------------------------------------------------------------------- C1


def test_c1_qdrant_is_internal_only(config: Any) -> None:
    qdrant = _service(config, "qdrant")
    assert "ports" not in qdrant
    assert "expose" not in qdrant
    assert set(qdrant["networks"]) == {"qdrant_net"}
    assert config["networks"]["qdrant_net"]["internal"] is True
    assert config["networks"]["default"].get("internal") in (None, False)


# ------------------------------------------------------------------------------- C2


def test_c2_api_holds_only_the_read_only_key_and_worker_the_admin_key(
    config: Any, env_values: dict[str, str]
) -> None:
    admin, read_only = env_values["QDRANT_API_KEY"], env_values["QDRANT_READ_ONLY_API_KEY"]
    assert admin != read_only
    api, worker = _service(config, "api"), _service(config, "worker")
    ingest = _service(config, "ingest-worker")
    agent = _service(config, "agent-worker")
    assert set(api["networks"]) == {"default", "qdrant_net"}
    # Phase 5: the agent-worker reaches Qdrant like every worker, and no model server by default.
    assert set(agent["networks"]) == {"default", "qdrant_net"}
    assert agent["environment"]["NEXUS_QDRANT_ACCESS"] == "admin"
    # Milestone 2.1: the agent-resume-worker is the same service with another queue.
    resume = _service(config, "agent-resume-worker")
    assert {k: v for k, v in resume.items() if k != "command"} == {
        k: v for k, v in agent.items() if k != "command"
    }
    assert set(worker["networks"]) == {"default", "qdrant_net"}
    assert set(ingest["networks"]) == {"default", "qdrant_net"}
    assert ingest["environment"]["NEXUS_QDRANT_API_KEY"] == admin  # ingestion writes vectors
    assert ingest["environment"]["NEXUS_QDRANT_ACCESS"] == "admin"
    assert api["environment"]["NEXUS_QDRANT_URL"] == "http://qdrant:6333"
    assert api["environment"]["NEXUS_QDRANT_API_KEY"] == read_only
    assert api["environment"]["NEXUS_QDRANT_ACCESS"] == "read_only"
    assert worker["environment"]["NEXUS_QDRANT_API_KEY"] == admin
    assert worker["environment"]["NEXUS_QDRANT_ACCESS"] == "admin"
    # Compared by value: the admin key appears nowhere in the api service definition.
    assert admin not in json.dumps(api)
    for name in ("beat", "migrate"):
        service = _service(config, name)
        assert "qdrant_net" not in service.get("networks", {})
        assert not QDRANT_ENV & set(service.get("environment", {}))
        assert admin not in json.dumps(service)
        assert read_only not in json.dumps(service)
    assert {"qdrant"} <= set(api["depends_on"])
    assert {"qdrant"} <= set(worker["depends_on"])


# ------------------------------------------------------------------------------- C3


@pytest.mark.parametrize("missing", ["QDRANT_API_KEY", "QDRANT_READ_ONLY_API_KEY"])
def test_c3_rendering_fails_without_either_key(
    env_values: dict[str, str], tmp_path: Path, missing: str
) -> None:
    values = {k: v for k, v in env_values.items() if k != missing}
    result = _render(_write_env(tmp_path / "missing.env", values))
    assert result.returncode != 0
    assert missing in result.stderr


# ------------------------------------------------------------------------------- C4


def test_c4_existing_services_are_unchanged(config: Any) -> None:
    """Existing services gain nothing from P0a; api/worker gain only the Qdrant variables."""
    ports = {
        "postgres": ["5432"],
        "redis": ["6379"],
        "rabbitmq": ["5672", "15672"],
        "seaweedfs": ["8333"],
    }
    for name in EXISTING:
        service = _service(config, name)
        assert set(service.get("networks", {"default": None})) == {"default"}, name
        assert "qdrant" not in service.get("depends_on", {}), name
        published = service.get("ports", [])
        assert [p["target"] for p in published] == [int(t) for t in ports.get(name, [])], name
        assert all(p["host_ip"] == "127.0.0.1" for p in published), name
    beat_env = _service(config, "beat")["environment"]
    worker_env = _service(config, "worker")["environment"]
    api_env = _service(config, "api")["environment"]
    assert {k: v for k, v in worker_env.items() if k not in QDRANT_ENV} == beat_env
    api_only = {"NEXUS_API_HOST", "NEXUS_API_PORT"} | set(EMBEDDING_ENV)
    assert {k: v for k, v in api_env.items() if k not in QDRANT_ENV | api_only} == beat_env
    rabbit = _service(config, "rabbitmq")
    assert rabbit["image"] == "rabbitmq:4.0-management-alpine"
    assert worker_env["NEXUS_CELERY_BROKER_URL"].startswith("amqp://nexus:")


# ------------------------------------------------------------------------------- C5


def test_c5_one_exact_image_reference_in_compose_and_ci(config: Any) -> None:
    assert _service(config, "qdrant")["image"] == QDRANT_REF
    compose_refs = re.findall(r"qdrant/qdrant:\S+", COMPOSE_FILE.read_text(encoding="utf-8"))
    ci_refs = re.findall(r"qdrant/qdrant:[^\s;\\\"']+", CI_FILE.read_text(encoding="utf-8"))
    assert compose_refs == [QDRANT_REF]
    assert ci_refs == [QDRANT_REF]


# ------------------------------------------------------------------------------- C6


def test_c6_qdrant_hardening(config: Any) -> None:
    qdrant = _service(config, "qdrant")
    assert "user" not in qdrant  # the image's own non-root user (1000:1000) is not overridden
    assert qdrant["read_only"] is True
    assert qdrant["tmpfs"] == ["/tmp"]  # noqa: S108 - container tmpfs
    assert qdrant["cap_drop"] == ["ALL"]
    assert "cap_add" not in qdrant
    assert "privileged" not in qdrant
    assert qdrant["security_opt"] == ["no-new-privileges:true"]
    mounts = {(v["type"], v["source"], v["target"]) for v in qdrant["volumes"]}
    assert mounts == {
        ("volume", "qdrant_storage", "/qdrant/storage"),
        ("volume", "qdrant_snapshots", "/qdrant/snapshots"),
    }
    env = qdrant["environment"]
    assert env["QDRANT__TELEMETRY_DISABLED"] == "true"
    assert env["QDRANT_INIT_FILE_PATH"] == "/tmp/.qdrant-initialized"  # noqa: S108
    assert set(env) == {
        "QDRANT__SERVICE__API_KEY",
        "QDRANT__SERVICE__READ_ONLY_API_KEY",
        "QDRANT__TELEMETRY_DISABLED",
        "QDRANT_INIT_FILE_PATH",
    }
    assert set(config["volumes"]) >= {"qdrant_storage", "qdrant_snapshots"}


# ------------------------------------------------------------------------------- C7 (G2.3)


def test_c7_only_api_and_ingest_worker_embed_from_a_read_only_cache(config: Any) -> None:
    # Phase 5 (ADR-0044): the agent-worker is the one other process that embeds; Milestone 2.1:
    # with its approval-resume twin.
    for name in ("api", "ingest-worker", "agent-worker", "agent-resume-worker"):
        service = _service(config, name)
        env = service["environment"]
        assert {k: env.get(k) for k in EMBEDDING_ENV} == EMBEDDING_ENV, name
        assert service["volumes"] == [{**MODEL_VOLUME_RO, "volume": {}}], name
    for name in ("worker", "beat", "migrate"):
        service = _service(config, name)
        assert not set(EMBEDDING_ENV) & set(service.get("environment", {})), name
        assert "embedding_models" not in json.dumps(service.get("volumes", [])), name
    assert "embedding_models" in config["volumes"]
    # The new worker gets exactly the general worker's environment plus the embedding settings.
    ingest_env = _service(config, "ingest-worker")["environment"]
    worker_env = _service(config, "worker")["environment"]
    assert {k: v for k, v in ingest_env.items() if k not in EMBEDDING_ENV} == worker_env
    agent_env = _service(config, "agent-worker")["environment"]
    assert {k: v for k, v in agent_env.items() if k not in EMBEDDING_ENV} == worker_env
    embedders = sorted(
        name for name, service in config["services"].items()
        if "NEXUS_EMBEDDING_PROVIDER" in (service.get("environment") or {})
    )  # fmt: skip
    assert embedders == ["agent-resume-worker", "agent-worker", "api", "ingest-worker"]


# ------------------------------------------------------------------------------- C8 (G2.3)


def _queues(command: list[str]) -> set[str]:
    for arg in command:
        if arg.startswith("--queues="):
            return set(arg.removeprefix("--queues=").split(","))
    return set()


def test_c8_ingest_queue_has_one_single_process_consumer(config: Any) -> None:
    from nexus.cli import EMBEDDING_WORKER_ARGS

    ingest = _service(config, "ingest-worker")
    assert ingest["command"][0] == "worker"
    assert set(ingest["command"][1:]) == EMBEDDING_WORKER_ARGS  # what `nexus worker` requires
    consumers = [
        name
        for name, service in config["services"].items()
        if (service.get("command") or [None])[0] == "worker"
        and "ingest" in _queues(service["command"])
    ]
    assert consumers == ["ingest-worker"]
    # G3.5 C: the range chain of large documents has the same single consumer.
    assert [
        name
        for name, service in config["services"].items()
        if (service.get("command") or [None])[0] == "worker"
        and "ingest_bulk" in _queues(service["command"])
    ] == ["ingest-worker"]
    assert _queues(_service(config, "worker")["command"]) == {"default", "evals"}


def test_c8b_agents_queue_has_one_single_process_consumer(config: Any) -> None:
    """Phase 5 (ADR-0044): agent runs embed queries, so only the agent-worker consumes them."""
    from nexus.cli import AGENT_WORKER_ARGS

    agent = _service(config, "agent-worker")
    assert agent["command"][0] == "worker"
    assert set(agent["command"][1:]) == AGENT_WORKER_ARGS  # what `nexus worker` requires
    assert [
        name
        for name, service in config["services"].items()
        if (service.get("command") or [None])[0] == "worker"
        and "agents" in _queues(service["command"])
    ] == ["agent-worker"]
    # Milestone 2.1: approval resumes have their own queue and their own worker pool; no worker
    # consumes both agent queues.
    from nexus.cli import AGENT_RESUME_WORKER_ARGS

    resume = _service(config, "agent-resume-worker")
    assert resume["command"][0] == "worker"
    assert set(resume["command"][1:]) == AGENT_RESUME_WORKER_ARGS
    assert [
        name
        for name, service in config["services"].items()
        if (service.get("command") or [None])[0] == "worker"
        and "agents_priority" in _queues(service["command"])
    ] == ["agent-resume-worker"]


# ------------------------------------------------------------------------------- C9 (G2.3)


def test_c9_memory_limits(config: Any) -> None:
    mib = 1024 * 1024
    # Limits checked against container measurements in the G2.4 smoke test (ADR-0026).
    assert int(_service(config, "api")["mem_limit"]) == 512 * mib
    assert int(_service(config, "worker")["mem_limit"]) == 1024 * mib
    assert int(_service(config, "ingest-worker")["mem_limit"]) == 768 * mib
    # Phase 5: not measured; sized like the ingest-worker (one model, one run).
    assert int(_service(config, "agent-worker")["mem_limit"]) == 768 * mib
    assert int(_service(config, "agent-resume-worker")["mem_limit"]) == 768 * mib


# ------------------------------------------------------------------------------- C10 (G2.3)


def test_c10_model_download_job_is_opt_in_and_holds_no_secrets(
    config: Any, models_config: Any, env_values: dict[str, str]
) -> None:
    assert "embedding-model-pull" not in config["services"]  # never started by the app profile
    job = _service(models_config, "embedding-model-pull")
    assert job["profiles"] == ["models"]
    assert job["command"] == ["embedding-model", "pull", "--cache-dir", "/models/fastembed"]
    assert job["volumes"] == [
        {"type": "volume", "source": "embedding_models", "target": "/models", "volume": {}}
    ]  # the only writer of the cache
    assert set(job["networks"]) == {"default"}  # downloads; never on qdrant_net
    assert job["restart"] == "no"
    assert job["read_only"] is True
    env = job["environment"]
    assert env["HF_HUB_DISABLE_XET"] == "1"
    assert "HF_HUB_OFFLINE" not in env
    assert not any(k.startswith("NEXUS_") for k in env)  # no application settings at all
    rendered = json.dumps(job)
    for name, value in env_values.items():
        if len(value) >= 8 and any(w in name for w in ("PASSWORD", "SECRET", "KEY")):
            assert value not in rendered, name


# ------------------------------------------------------------------------------- C11 (G2.7)

OLLAMA_OVERRIDE = COMPOSE_FILE.parent / "ollama.override.yml"


def _render_json(env_values: dict[str, str], tmp_path: Path, profile: str) -> Any:
    env_file = _write_env(tmp_path / "ollama.env", env_values)
    result = _render(env_file, profile=profile, extra=(OLLAMA_OVERRIDE,))
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_c11_ollama_is_internal_only_and_the_pull_job_is_opt_in(
    env_values: dict[str, str], tmp_path: Path
) -> None:
    app = _render_json(env_values, tmp_path, "app")
    ollama = _service(app, "ollama")
    assert ollama["image"].startswith("ollama/ollama:0.40.17@sha256:")
    assert set(ollama["networks"]) == {"llm_net"}
    assert "ports" not in ollama
    assert app["networks"]["llm_net"]["internal"] is True
    assert ollama["read_only"] is True
    assert ollama["cap_drop"] == ["ALL"]
    assert ollama["security_opt"] == ["no-new-privileges:true"]
    assert int(ollama["mem_limit"]) == 6 * 1024**3
    # Only the api and (Phase 5, ADR-0044) the agent-worker join llm_net, both through the
    # gateway, and they get the fixed internal address. The general worker stays off it.
    members = sorted(
        n for n, svc in app["services"].items() if "llm_net" in svc.get("networks", {})
    )
    assert members == ["agent-resume-worker", "agent-worker", "api", "ollama"]
    for name in ("api", "agent-worker", "agent-resume-worker"):
        env = _service(app, name)["environment"]
        assert env["NEXUS_LLM_OLLAMA_URL"] == "http://ollama:11434", name
    assert "ollama-model-pull" not in app["services"]  # never started by `up --profile app`
    pull = _service(_render_json(env_values, tmp_path, "llm-models"), "ollama-model-pull")
    assert pull["profiles"] == ["llm-models"]
    assert set(pull["networks"]) == {"default"}  # the only container that downloads
    assert pull["environment"]["NEXUS_OLLAMA_MODEL"] == "llama3.2:3b"
    assert len(pull["environment"]["NEXUS_OLLAMA_MODEL_SHA256"]) == 64
    assert pull["restart"] == "no"


def test_c11_the_base_file_is_unchanged_without_the_override(config: Any) -> None:
    assert "ollama" not in config["services"]
    assert "llm_net" not in config["networks"]
    assert "NEXUS_LLM_OLLAMA_URL" not in _service(config, "api")["environment"]


# ------------------------------------------------------------------------------- C12 (G2.12)

QUALITY_OVERRIDE = COMPOSE_FILE.parent / "ollama-quality.override.yml"
QWEN_WEIGHTS = "a8cc1361f3145dc01f6d77c6c82c9116b9ffe3c97b34716fe20418455876c40e"


def _render_quality(env_values: dict[str, str], tmp_path: Path, profile: str) -> Any:
    env_file = _write_env(tmp_path / "quality.env", env_values)
    result = _render(env_file, profile=profile, extra=(OLLAMA_OVERRIDE, QUALITY_OVERRIDE))
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_c12_the_default_profile_keeps_6g_and_disables_ollama_cloud(
    env_values: dict[str, str], tmp_path: Path
) -> None:
    ollama = _service(_render_json(env_values, tmp_path, "app"), "ollama")
    assert int(ollama["mem_limit"]) == 6 * 1024**3  # not raised for the quality model
    assert ollama["environment"]["OLLAMA_NO_CLOUD"] == "1"
    assert ollama["environment"]["OLLAMA_MAX_LOADED_MODELS"] == "1"


def test_c12_the_quality_profile_raises_only_ollama_memory_and_keeps_isolation(
    env_values: dict[str, str], tmp_path: Path
) -> None:
    app = _render_quality(env_values, tmp_path, "app")
    ollama = _service(app, "ollama")
    assert int(ollama["mem_limit"]) == 16 * 1024**3  # G2.11: qwen3:14b peaked at 14.1 GiB
    assert ollama["environment"]["OLLAMA_NO_CLOUD"] == "1"
    assert set(ollama["networks"]) == {"llm_net"}
    assert "ports" not in ollama
    assert app["networks"]["llm_net"]["internal"] is True
    assert ollama["read_only"] is True
    assert ollama["cap_drop"] == ["ALL"]
    assert "ollama-quality-model-pull" not in app["services"]  # never started by `up`
    # Nothing else changes: the api still talks to the same internal address.
    assert _service(app, "api")["environment"]["NEXUS_LLM_OLLAMA_URL"] == "http://ollama:11434"


def test_c12_the_quality_pull_job_is_opt_in_and_pins_the_benchmarked_weights(
    env_values: dict[str, str], tmp_path: Path
) -> None:
    pull = _service(_render_quality(env_values, tmp_path, "llm-models-quality"),
                    "ollama-quality-model-pull")  # fmt: skip
    assert pull["profiles"] == ["llm-models-quality"]
    assert set(pull["networks"]) == {"default"}  # the only downloader
    assert pull["environment"]["NEXUS_OLLAMA_MODEL"] == "qwen3:14b"
    assert pull["environment"]["NEXUS_OLLAMA_MODEL_SHA256"] == QWEN_WEIGHTS
    assert (
        pull["image"] == _service(_render_quality(env_values, tmp_path, "app"), "ollama")["image"]
    )  # the same pinned image: no new image for the quality model
    assert pull["restart"] == "no"
    # The default pull job is unchanged (llama3.2:3b).
    default_pull = _service(_render_json(env_values, tmp_path, "llm-models"), "ollama-model-pull")
    assert default_pull["environment"]["NEXUS_OLLAMA_MODEL"] == "llama3.2:3b"
