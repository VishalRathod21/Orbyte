"""deploy/cloud-demo/preflight.py refuses any settings the read-only demo was not rehearsed with."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[3]
CLOUD = REPO / "deploy" / "cloud-demo"

EDGE = "e" * 40
HOST_PASSWORD = "host-password-0123456789"
GOOD_API = {
    "NEXUS_ENV": "production",
    "NEXUS_LOG_FORMAT": "json",
    "NEXUS_LOG_LEVEL": "INFO",
    "NEXUS_AUTH_COOKIE_SECURE": "true",
    "NEXUS_QDRANT_ACCESS": "read_only",
    "NEXUS_EMBEDDING_THREADS": "1",
    "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
    "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required",
    "NEXUS_SIGNUP_ENABLED": "false",
    "NEXUS_AUTH_ALLOWED_ORIGINS": "https://orbyte-demo.pages.dev",
    "NEXUS_EDGE_KEY": EDGE,
    "NEXUS_DATABASE_URL": "postgresql+asyncpg://nexus_app:HIDDENDB@ep-a.aws.neon.tech/demo?ssl=verify-full",
    "NEXUS_REDIS_URL": "rediss://default:HIDDENREDIS@r.upstash.io:6379/0",
    "NEXUS_CELERY_RESULT_BACKEND": (
        "rediss://default:HIDDENREDIS@r.upstash.io:6379/0?ssl_cert_reqs=required"
    ),
    "NEXUS_CELERY_BROKER_URL": "amqps://user:HIDDENAMQP@host.cloudamqp.com/vhost",
    "NEXUS_S3_ENDPOINT_URL": "https://s3.us-east-005.backblazeb2.com",
    "NEXUS_S3_BUCKET": "orbyte-demo-samples",
    "NEXUS_S3_REGION": "us-east-005",
    "NEXUS_S3_ACCESS_KEY_ID": "HIDDENS3ID",
    "NEXUS_S3_SECRET_ACCESS_KEY": "HIDDENS3KEY",
    "NEXUS_QDRANT_URL": "https://abc.eu-central-1.aws.cloud.qdrant.io:6333",
    "NEXUS_QDRANT_API_KEY": "q" * 40,
    "NEXUS_CSRF_SECRET": "c" * 40,
    "NEXUS_JWT_KEY_ID": "kid-1",
    "NEXUS_JWT_SIGNING_KEY": "HIDDENJWTKEY",
}
GOOD_PAGES = {
    "ORBYTE_API_ORIGIN": "https://orbyte-demo-api.onrender.com",
    "ORBYTE_DEMO_TENANT_SLUG": "larkspur-demo",
    "ORBYTE_DEMO_GUEST_EMAIL_DOMAIN": "visitors.orbyte-demo.example.org",
    "ORBYTE_DEMO_HOST_EMAIL": "demo-host@orbyte-demo.example.org",
    "ORBYTE_DEMO_HOST_PASSWORD": HOST_PASSWORD,
    "ORBYTE_EDGE_KEY": EDGE,
}


@pytest.fixture(scope="module")
def preflight() -> ModuleType:
    spec = importlib.util.spec_from_file_location("cloud_demo_preflight", CLOUD / "preflight.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(
    preflight: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    api: dict[str, str],
    pages: dict[str, str],
    *extra: str,
) -> tuple[int, str]:
    api_file, pages_file = tmp_path / "api.env", tmp_path / "pages.env"
    api_file.write_text("".join(f"{k}={v}\n" for k, v in api.items()), encoding="utf-8")
    pages_file.write_text("".join(f"{k}={v}\n" for k, v in pages.items()), encoding="utf-8")
    code = preflight.main(["--api-env", str(api_file), "--pages-env", str(pages_file), *extra])
    return code, capsys.readouterr().out


def test_the_rehearsed_settings_pass_and_no_value_is_printed(
    preflight: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(preflight, tmp_path, capsys, GOOD_API, GOOD_PAGES)
    assert code == 0, out
    assert "FAIL" not in out
    assert "every rule holds" in out
    for value in (*GOOD_API.values(), *GOOD_PAGES.values()):
        if len(value) > 8:
            assert value not in out, "a setting's value was printed"
    assert "HIDDEN" not in out


Break = tuple[str, dict[str, str | None], str]


def _weaker_tls(query: str) -> Break:
    url = f"postgresql+asyncpg://nexus_app:HIDDENDB@ep-a.neon.tech/demo{query}"
    name = f"database TLS weaker than verify-full: {query}"
    return name, {"NEXUS_DATABASE_URL": url}, "verifies the server"


API_BREAKS: list[Break] = [
    ("local environment", {"NEXUS_ENV": "local"}, "NEXUS_ENV has the rehearsed value"),
    ("sign-up left on", {"NEXUS_SIGNUP_ENABLED": "true"}, "NEXUS_SIGNUP_ENABLED is false"),
    ("insecure cookies", {"NEXUS_AUTH_COOKIE_SECURE": "false"}, "NEXUS_AUTH_COOKIE_SECURE"),
    ("admin vector access", {"NEXUS_QDRANT_ACCESS": "admin"}, "NEXUS_QDRANT_ACCESS"),
    ("debug logs", {"NEXUS_LOG_LEVEL": "DEBUG"}, "NEXUS_LOG_LEVEL"),
    ("no edge key", {"NEXUS_EDGE_KEY": None}, "NEXUS_EDGE_KEY is set"),
    ("short edge key", {"NEXUS_EDGE_KEY": "short"}, "NEXUS_EDGE_KEY has at least 32 bytes"),
    (
        "http site",
        {"NEXUS_AUTH_ALLOWED_ORIGINS": "http://orbyte-demo.pages.dev"},
        "one https origin",
    ),
    (
        "two origins",
        {"NEXUS_AUTH_ALLOWED_ORIGINS": "https://a.pages.dev,https://b.pages.dev"},
        "one https origin",
    ),
    (
        "database without TLS",
        {"NEXUS_DATABASE_URL": "postgresql+asyncpg://nexus_app:HIDDENDB@ep-a.neon.tech/demo"},
        "verifies the server",
    ),
    *[
        _weaker_tls(query)
        for query in (
            "?ssl=require",
            "?ssl=verify-ca",
            "?ssl=prefer",
            "?ssl=allow",
            "?ssl=disable",
            "?ssl=true",
            "?sslmode=verify-full",
            "?ssl=verify-full&sslmode=disable",
            "?ssl=verify-full&ssl=require",
            "?ssl=require&ssl=verify-full",
            "?ssl=verify-full&sslrootcert=/etc/other-roots.pem",
            "?ssl=verify-full&direct_tls=false",
            "?ssl=VERIFY-FULL",
        )
    ],
    (
        "database as the schema owner",
        {
            "NEXUS_DATABASE_URL": "postgresql+asyncpg://nexus_owner:HIDDENDB@ep-a.neon.tech/demo?ssl=verify-full"
        },
        "signs in as nexus_app",
    ),
    (
        "pooled database endpoint",
        {
            "NEXUS_DATABASE_URL": "postgresql+asyncpg://nexus_app:HIDDENDB@ep-a-pooler.neon.tech/demo?ssl=verify-full"
        },
        "direct endpoint",
    ),
    (
        "plain redis",
        {"NEXUS_REDIS_URL": "redis://default:HIDDENREDIS@r.upstash.io:6379/0"},
        "rediss",
    ),
    (
        "second redis database",
        {"NEXUS_REDIS_URL": "rediss://default:HIDDENREDIS@r.upstash.io:6379/1"},
        "uses database 0",
    ),
    (
        "result backend without certificate requirement",
        {"NEXUS_CELERY_RESULT_BACKEND": "rediss://default:HIDDENREDIS@r.upstash.io:6379/0"},
        "ssl_cert_reqs=required",
    ),
    (
        "result backend that skips verification",
        {
            "NEXUS_CELERY_RESULT_BACKEND": "rediss://default:HIDDENREDIS@r.upstash.io:6379/0?ssl_cert_reqs=none"
        },
        "ssl_cert_reqs=required",
    ),
    ("plain broker", {"NEXUS_CELERY_BROKER_URL": "amqp://user:HIDDENAMQP@host/vhost"}, "amqps"),
    (
        "plain storage",
        {"NEXUS_S3_ENDPOINT_URL": "http://s3.example.org"},
        "NEXUS_S3_ENDPOINT_URL is https",
    ),
    (
        "plain vector store",
        {"NEXUS_QDRANT_URL": "http://q.example.org:6333"},
        "NEXUS_QDRANT_URL is https",
    ),
    (
        "old checksum framing",
        {"AWS_REQUEST_CHECKSUM_CALCULATION": "when_supported"},
        "AWS_REQUEST_CHECKSUM",
    ),
    (
        "placeholder left in",
        {"NEXUS_S3_BUCKET": "change-me"},
        "NEXUS_S3_BUCKET is not a placeholder",
    ),
    ("a model key", {"NEXUS_LLM_GROQ_API_KEY": "g" * 40}, "retrieval-only"),
    (
        "a model routes text",
        {"ORBYTE_LLM_MODELS_TOML": "[[models]]"},
        "retrieval-only",
    ),
    ("an answer alias", {"NEXUS_RAG_MODEL_ALIAS": "demo"}, "retrieval-only"),
    ("a model ceiling", {"NEXUS_LLM_REQUESTS_PER_DAY_PER_WORKSPACE": "400"}, "retrieval-only"),
    ("a local model server", {"NEXUS_LLM_OLLAMA_URL": "http://ollama:11434"}, "retrieval-only"),
    ("a models file", {"NEXUS_LLM_MODELS_FILE": "/etc/models.toml"}, "retrieval-only"),
    ("a judge model", {"NEXUS_JUDGE_MODEL_ALIAS": "judge"}, "retrieval-only"),
    ("a Gemini key", {"NEXUS_LLM_GEMINI_API_KEY": "g" * 40}, "retrieval-only"),
    ("another vendor's key", {"OPENAI_API_KEY": "o" * 40}, "retrieval-only"),
    ("a provider address", {"OLLAMA_HOST": "http://ollama:11434"}, "retrieval-only"),
    ("an external-inference switch", {"NEXUS_EXTERNAL_INFERENCE": "true"}, "retrieval-only"),
    (
        "tool servers",
        {"NEXUS_MCP_SERVERS_FILE": "/etc/tools.toml"},
        "NEXUS_MCP_SERVERS_FILE is not set",
    ),
    (
        "migration credentials",
        {"NEXUS_DATABASE_MIGRATION_URL": "postgresql+asyncpg://nexus_owner:x@h/d"},
        "NEXUS_DATABASE_MIGRATION_URL is not set",
    ),
    (
        "the fake embedder",
        {"NEXUS_EMBEDDING_PROVIDER": "fake"},
        "NEXUS_EMBEDDING_PROVIDER is not set",
    ),
    (
        "an unknown setting",
        {"NEXUS_SOMETHING_NEW": "1"},
        "NEXUS_SOMETHING_NEW is a reviewed setting",
    ),
    (
        "a replaced certificate bundle",
        {"PGSSLROOTCERT": "/etc/other-roots.pem"},
        "PGSSLROOTCERT is not set",
    ),
    (
        "a replaced system bundle",
        {"SSL_CERT_FILE": "/etc/other-roots.pem"},
        "SSL_CERT_FILE is not set",
    ),
    ("verification switched off", {"PYTHONHTTPSVERIFY": "0"}, "PYTHONHTTPSVERIFY is not set"),
    ("a second place for the TLS mode", {"PGSSLMODE": "require"}, "PGSSLMODE is not set"),
    ("one secret used twice", {"NEXUS_CSRF_SECRET": EDGE}, "all differ"),
]


@pytest.mark.parametrize(
    ("change", "rule"),
    [(change, rule) for _, change, rule in API_BREAKS],
    ids=[name for name, _, _ in API_BREAKS],
)
def test_each_unsafe_api_setting_fails_closed(
    preflight: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, str | None],
    rule: str,
) -> None:
    api = {k: v for k, v in {**GOOD_API, **change}.items() if v is not None}
    code, out = _run(preflight, tmp_path, capsys, api, GOOD_PAGES)
    assert code == 1
    failed = [line for line in out.splitlines() if line.startswith("FAIL")]
    assert any(rule in line for line in failed), out
    assert "HIDDEN" not in out
    assert "Do not deploy" in out


PAGES_BREAKS: list[tuple[str, dict[str, str | None], str]] = [
    (
        "http API",
        {"ORBYTE_API_ORIGIN": "http://orbyte-demo-api.onrender.com"},
        "ORBYTE_API_ORIGIN is one https",
    ),
    (
        "API with a slash",
        {"ORBYTE_API_ORIGIN": "https://orbyte-demo-api.onrender.com/"},
        "ORBYTE_API_ORIGIN",
    ),
    (
        "the site as its own API",
        {"ORBYTE_API_ORIGIN": "https://orbyte-demo.pages.dev"},
        "different origins",
    ),
    ("another edge key", {"ORBYTE_EDGE_KEY": "x" * 40}, "equals the API's NEXUS_EDGE_KEY"),
    ("public mail domain", {"ORBYTE_DEMO_GUEST_EMAIL_DOMAIN": "gmail.com"}, "no real mailbox"),
    ("short host password", {"ORBYTE_DEMO_HOST_PASSWORD": "short"}, "at least 16 characters"),
    (
        "host password missing",
        {"ORBYTE_DEMO_HOST_PASSWORD": None},
        "ORBYTE_DEMO_HOST_PASSWORD is set",
    ),
    ("unknown site setting", {"ORBYTE_DEBUG": "1"}, "ORBYTE_DEBUG is a reviewed setting"),
    ("a model key on the site", {"ORBYTE_GROQ_API_KEY": "g" * 40}, "retrieval-only"),
    ("a model name on the site", {"ORBYTE_MODEL": "llama"}, "retrieval-only"),
    ("host password reused", {"ORBYTE_DEMO_HOST_PASSWORD": "c" * 40}, "not reused"),
]


@pytest.mark.parametrize(
    ("change", "rule"),
    [(change, rule) for _, change, rule in PAGES_BREAKS],
    ids=[name for name, _, _ in PAGES_BREAKS],
)
def test_each_unsafe_site_setting_fails_closed(
    preflight: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, str | None],
    rule: str,
) -> None:
    pages = {k: v for k, v in {**GOOD_PAGES, **change}.items() if v is not None}
    code, out = _run(preflight, tmp_path, capsys, GOOD_API, pages)
    assert code == 1
    assert any(rule in line for line in out.splitlines() if line.startswith("FAIL")), out


def test_sign_up_may_be_on_only_while_seeding(
    preflight: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = {**GOOD_API, "NEXUS_SIGNUP_ENABLED": "true"}
    code, out = _run(preflight, tmp_path, capsys, api, GOOD_PAGES, "--seeding")
    assert code == 0, out
    assert "run again without --seeding" in out


def test_a_missing_file_and_the_example_files_fail(
    preflight: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nothing.env"
    assert preflight.main(["--api-env", str(missing), "--pages-env", str(missing)]) == 1
    capsys.readouterr()
    code = preflight.main(
        [
            "--api-env",
            str(CLOUD / "api.env.example"),
            "--pages-env",
            str(CLOUD / "pages.env.example"),
        ]
    )
    assert code == 1
    assert "is not a placeholder" in capsys.readouterr().out


def test_the_examples_and_the_host_blueprint_name_exactly_the_reviewed_settings(
    preflight: ModuleType,
) -> None:
    def names(path: Path) -> set[str]:
        lines = path.read_text(encoding="utf-8").splitlines()
        return {line.split("=", 1)[0] for line in lines if line[:1].isalpha() and "=" in line}

    reviewed = set(preflight.API_REQUIRED) | set(preflight.API_OPTIONAL)
    assert not [name for name in reviewed if preflight.INFERENCE_NAME.search(name)]
    assert names(CLOUD / "api.env.example") == reviewed
    assert names(CLOUD / "pages.env.example") == set(preflight.PAGES_REQUIRED)
    assert names(CLOUD / "vercel.env.example") == set(preflight.PAGES_REQUIRED)
    blueprint = (CLOUD / "render.yaml").read_text(encoding="utf-8")
    root_blueprint = (REPO / "render.yaml").read_text(encoding="utf-8")
    assert (
        root_blueprint[root_blueprint.index("services:") :]
        == blueprint[blueprint.index("services:") :]
    )
    keys = {line.split("key:", 1)[1].strip() for line in blueprint.splitlines() if "- key:" in line}
    assert keys == reviewed
    assert not [key for key in keys if preflight.INFERENCE_NAME.search(key)]
    # Strict where it matters: production, sign-up off, read-only vector key, liveness only.
    for line in (
        "key: NEXUS_ENV\n        value: production",
        'key: NEXUS_SIGNUP_ENABLED\n        value: "false"',
        "key: NEXUS_QDRANT_ACCESS\n        value: read_only",
        'key: NEXUS_AUTH_COOKIE_SECURE\n        value: "true"',
        "healthCheckPath: /healthz",
        "autoDeploy: false",
    ):
        assert line in blueprint, line
    assert "ssl_cert_reqs=required" in blueprint
    assert "plan: free" in blueprint


def test_site_env_flag_is_accepted_alongside_pages_env(
    preflight: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api_file, site_file = tmp_path / "api.env", tmp_path / "vercel.env"
    api_file.write_text("".join(f"{k}={v}\n" for k, v in GOOD_API.items()), encoding="utf-8")
    site_file.write_text("".join(f"{k}={v}\n" for k, v in GOOD_PAGES.items()), encoding="utf-8")
    code = preflight.main(["--api-env", str(api_file), "--site-env", str(site_file)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "every rule holds" in out


def test_the_summary_reports_retrieval_only_and_an_unreadable_file_is_refused(
    preflight: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(preflight, tmp_path, capsys, GOOD_API, GOOD_PAGES)
    assert code == 0
    assert "ok    api: retrieval-only, no inference provider or model is configured" in out
    assert "ok    site: retrieval-only, no inference provider or model is configured" in out
    unreadable = tmp_path / "unreadable.env"
    unreadable.write_bytes(bytes([0xFF, 0xFE, 0x00]) + b"NEXUS_EDGE_KEY=" + bytes([0xFF]))
    assert preflight.main(["--api-env", str(unreadable), "--pages-env", str(unreadable)]) == 1
    assert "the file can be read" in capsys.readouterr().out
