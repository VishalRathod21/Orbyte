"""Centralized, typed configuration.

All configuration comes from environment variables prefixed ``NEXUS_`` (12-factor; K8s-compatible).
Every variable is documented in ``docs/configuration.md``. Secrets are ``SecretStr`` so they are
never rendered in logs, reprs or error messages.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from nexus.core.security.keys import (
    KeyFormatError,
    load_ed25519_private_key,
    load_ed25519_public_key,
    validate_kid,
)

# Optional dotenv files for host-based development, relative to the working directory (./backend):
# the repository-root .env first, then backend/.env (later files win). Real environment variables
# always take precedence. Containers have no .env file; compose injects variables explicitly.
ENV_FILES = ("../.env", ".env")


class Environment(StrEnum):
    LOCAL = "local"
    CI = "ci"
    STAGING = "staging"
    PRODUCTION = "production"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


class QdrantAccess(StrEnum):
    """The operator-declared role of the Qdrant key a process holds (ADR-0022).

    A label, not proof: only the Qdrant server knows a key's real permission. Deployment
    verification (scripts/verify_qdrant_deployment.sh) proves the deployed keys.
    """

    READ_ONLY = "read_only"  # the API: retrieval only
    ADMIN = "admin"  # the worker: owns every mutation


class EmbeddingProvider(StrEnum):
    """Which embedder a process uses (G2.3; ADR-0026). Unset = this process does not embed."""

    FASTEMBED = "fastembed"  # the approved local model, CPU only, from a pre-filled cache
    FAKE = "fake"  # deterministic word hashing: tests and local development only


class ConfigurationError(RuntimeError):
    """A process was started with configuration meant for a different process role."""


PositiveInt = Annotated[int, Field(gt=0)]
PositiveFloat = Annotated[float, Field(gt=0)]

_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")
# scheme://host[:port] with an optional trailing slash: no credentials, path, query or fragment.
_QDRANT_URL_RE = re.compile(r"^(https?)://[A-Za-z0-9.-]+(:[0-9]{1,5})?/?$")
# Ollama: plain http to a local host only (no credentials, path, query or other host).
_OLLAMA_URL_RE = re.compile(r"^http://(ollama|localhost|127\.0\.0\.1|\[::1\])(:[0-9]{1,5})?/?$")
MIN_QDRANT_KEY_BYTES = 16
MIN_LLM_KEY_BYTES = 8
MIN_SECRET_BYTES = 32
MAX_PREVIOUS_SECRETS = 5


def _split_csv(value: Any) -> Any:
    """Comma-separated env value -> tuple (empty string -> empty tuple)."""
    if isinstance(value, str):
        return tuple(item.strip() for item in value.split(",") if item.strip())
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # --- runtime
    env: Environment = Environment.LOCAL
    service_name: str = "nexus"
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    log_format: LogFormat = LogFormat.JSON

    # --- HTTP API
    api_host: str = "127.0.0.1"
    api_port: Annotated[int, Field(gt=0, lt=65536)] = 8000
    api_shutdown_grace_seconds: PositiveInt = 20
    readiness_timeout_seconds: PositiveFloat = 3.0

    # --- PostgreSQL
    # Runtime connections use the least-privileged `nexus_app` role.
    database_url: SecretStr
    database_pool_size: PositiveInt = 10
    database_max_overflow: Annotated[int, Field(ge=0)] = 10
    database_pool_timeout_seconds: PositiveFloat = 10.0
    database_statement_timeout_ms: PositiveInt = 30_000

    # --- Redis (cache, rate limiting, locks, pub/sub, Celery result backend)
    redis_url: SecretStr

    # --- Celery / RabbitMQ
    celery_broker_url: SecretStr
    celery_result_backend: SecretStr
    celery_result_expires_seconds: PositiveInt = 86_400

    # --- Object storage (S3-compatible; MinIO in local dev)
    s3_bucket: str
    s3_region: str = "us-east-1"
    # Unset for AWS S3 (default endpoint). Set to MinIO's URL in dev.
    s3_endpoint_url: str | None = None
    # Endpoint used when generating presigned URLs for clients (e.g. http://localhost:9000 when the
    # app reaches MinIO at http://minio:9000 inside Docker). Defaults to s3_endpoint_url.
    s3_public_endpoint_url: str | None = None
    # Unset to use the default AWS credential chain (IAM role / IRSA / instance profile).
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_force_path_style: bool = True
    s3_presign_ttl_seconds: Annotated[int, Field(gt=0, le=604_800)] = 900

    # --- Qdrant vector store (P0a; ADR-0022). Unset URL = no vector store (and no readiness check).
    # http:// only in local/ci (isolated internal network); staging/production require https://.
    qdrant_url: str | None = None
    # The one key this process holds: the API gets the read-only key, the worker the admin key.
    qdrant_api_key: SecretStr | None = None
    qdrant_access: QdrantAccess | None = None
    qdrant_timeout_seconds: PositiveInt = 5

    # --- LLM gateway (task G1; ADR-0024). Unset file = no models; unset key = provider absent.
    # Provider keys come only from these variables (ADR-0021): never the database, API or logs.
    # There is deliberately NO base-URL setting: each provider's endpoint is a constant in
    # nexus.modules.gateway.providers.openai_compatible, so configuration can never redirect a
    # key or a prompt to another host.
    llm_models_file: Path | None = None
    # Phase 6 (ADR-0045): operator-declared MCP tool servers (TOML). Unset: no registered tools.
    mcp_servers_file: Path | None = None
    llm_groq_api_key: SecretStr | None = None
    llm_gemini_api_key: SecretStr | None = None
    # Total deadline for one chat request, including the single permitted retry.
    llm_request_timeout_seconds: Annotated[float, Field(gt=0, le=60)] = 60.0
    llm_connect_timeout_seconds: Annotated[float, Field(gt=0, le=30)] = 5.0
    # Provider calls in progress per process; beyond it requests get 503 (no queueing).
    llm_max_concurrent_requests: Annotated[int, Field(ge=1, le=1024)] = 16
    # Quality-tier routes (G2.13, ADR-0035), per workspace, enforced in Redis across processes:
    # requests in flight (beyond: 429 quality_concurrency_limited) and admitted requests per UTC
    # day (beyond: 429 quality_quota_exceeded; 0 = no daily quota). Standard routes ignore both.
    llm_quality_max_concurrent_per_workspace: Annotated[int, Field(ge=1, le=64)] = 1
    llm_quality_requests_per_day_per_workspace: Annotated[int, Field(ge=0, le=1_000_000)] = 200
    # Phase 2 (ADR-0041): model requests per workspace per UTC day across ALL routes (standard
    # included); beyond: 429 workspace_quota_exceeded. 0 = no limit (default, unchanged
    # behaviour). Fails closed (503) when set and Redis is unreachable.
    llm_requests_per_day_per_workspace: Annotated[int, Field(ge=0, le=100_000_000)] = 0
    # Phase 5 (ADR-0044): queued, running or waiting agent runs per workspace; a start beyond it
    # is refused with 429 agent_run_limit.
    agent_max_active_runs_per_workspace: Annotated[int, Field(ge=1, le=100)] = 3
    # Phase 7 (ADR-0046): how long a tool call waits for a human decision before its run ends
    # as timed_out (approval_expired). 1 minute to 7 days.
    agent_approval_ttl_seconds: Annotated[int, Field(ge=60, le=604_800)] = 86_400
    # F1 fix: the lease of a leased tenant task's lock (agent runs, approval resumes,
    # evaluations). The owner renews it every lease/4 while it works; a crashed worker's lock
    # expires within one lease, and its redelivered task then resumes the work.
    task_lock_lease_seconds: Annotated[int, Field(ge=5, le=300)] = 60
    # Milestone 2: cases scored per evaluation task. A run is a chain of batches of this size
    # (one task each, the next published by the previous), so no delivery stays unacknowledged
    # near RabbitMQ's 30-minute consumer timeout. A case takes 5-12 s on the pilot; at worst one
    # model call (the route's deadline, 60 s by default, up to 600 s per route) plus retrieval.
    # The first batch lowers the size so that every case timing out still fits in 20 minutes
    # (evaluations.executor.batch_size), and the whole run keeps that size.
    eval_batch_cases: Annotated[int, Field(ge=1, le=25)] = 10
    # Milestone 4.1 (retention): the purge role's connection, set ONLY for the retention-worker
    # and the `nexus retention` CLI (role nexus_purge: EXECUTE on the purge functions, no table
    # privileges). The API and the other workers never receive it.
    purge_database_url: SecretStr | None = None
    # How often beat publishes the retention sweep (0: never; the CLI can still run it).
    retention_sweep_interval_seconds: Annotated[int, Field(ge=0, le=86_400)] = 3600
    # Records per class and workspace in one sweep transaction (bounded transactions).
    retention_batch_size: Annotated[int, Field(ge=1, le=5000)] = 500
    # Milestone 4.1 closure: the deletion ledger's own bucket and credentials (retention-worker
    # and `nexus retention` only). Never the document bucket. Final follow-up: in staging and
    # production the ledger needs its OWN storage endpoint (an independent failure domain: never
    # the document storage server), set explicitly, over https; local/ci may reuse S3's endpoint.
    retention_ledger_bucket: str | None = None
    retention_ledger_endpoint_url: str | None = None
    retention_ledger_region: str | None = None  # defaults to NEXUS_S3_REGION
    retention_ledger_access_key_id: SecretStr | None = None
    retention_ledger_secret_access_key: SecretStr | None = None
    # How often beat publishes the ledger flush (the outbox drain). 0: only after purges.
    retention_ledger_flush_interval_seconds: Annotated[int, Field(ge=0, le=3600)] = 60
    # Milestone 5 (durable scheduling): beat only publishes a tick this often; the tick claims due
    # jobs from the database schedule (scheduled_jobs). 0: the legacy beat schedule publishes the
    # retention jobs directly (no persisted state, no task recovery).
    scheduler_tick_seconds: Annotated[int, Field(ge=0, le=300)] = 15
    # A claimed run whose message never started within this is ``lost`` and the job is claimed
    # again (bounded by the job's interval).
    scheduler_dispatch_lease_seconds: Annotated[int, Field(ge=10, le=3600)] = 120
    # Milestone 5 (lost-message recovery): how often the task reconciler runs (0: never).
    task_recovery_interval_seconds: Annotated[int, Field(ge=0, le=3600)] = 60
    # Candidates handled per pass (bounded work, no publication storm).
    task_recovery_batch: Annotated[int, Field(ge=1, le=1000)] = 100
    # When a database task counts as stranded (seconds without its message making progress). The
    # database enforces lower bounds. agent_stale stays well above the task lease (60 s) so a
    # crashed worker's redelivery always gets the first chance.
    task_recovery_agent_queued_seconds: Annotated[int, Field(ge=30, le=86_400)] = 120
    task_recovery_agent_stale_seconds: Annotated[int, Field(ge=60, le=86_400)] = 300
    task_recovery_eval_queued_seconds: Annotated[int, Field(ge=30, le=86_400)] = 120
    task_recovery_eval_stale_seconds: Annotated[int, Field(ge=300, le=86_400)] = 1800
    task_recovery_doc_pending_seconds: Annotated[int, Field(ge=60, le=86_400)] = 600
    task_recovery_doc_stale_seconds: Annotated[int, Field(ge=300, le=86_400)] = 900
    # Counted re-publications per stranded state before the terminal outcome, the backoff between
    # them (doubling from the base, capped), and the ceiling across states of one target.
    task_recovery_max_attempts: Annotated[int, Field(ge=1, le=20)] = 5
    task_recovery_backoff_seconds: Annotated[int, Field(ge=10, le=3600)] = 60
    task_recovery_backoff_max_seconds: Annotated[int, Field(ge=60, le=86_400)] = 1800
    task_recovery_max_total_attempts: Annotated[int, Field(ge=1, le=1000)] = 20
    # Phase 2 (ADR-0041): per-provider circuit breaker: consecutive provider-side failures before
    # requests to it are refused for the cooldown (503 provider_circuit_open).
    llm_circuit_failure_threshold: Annotated[int, Field(ge=1, le=100)] = 5
    llm_circuit_cooldown_seconds: Annotated[float, Field(ge=1, le=600)] = 30.0

    # --- Observability (Phase 4; ADR-0043). Bearer token for GET /metrics. Unset: the endpoint
    # is open locally and answers 404 in staging and production (never open by accident).
    metrics_token: SecretStr | None = None
    # --- Edge key (cloud demo). When set, every request except GET /healthz must carry it in
    # the X-Nexus-Edge-Key header, so the API answers only the reverse proxy that holds the key.
    # For hosts where the API has its own public address next to the proxy's: without it, a
    # caller going around the proxy could send its own X-Forwarded-For. Unset: no check.
    edge_key: SecretStr | None = None
    # Local Ollama server (G2.7; ADR-0030). http:// on a local host only: `ollama` (the Compose
    # service on the no-egress llm_net), localhost, 127.0.0.1 or [::1]. Unset = ollama routes 503.
    llm_ollama_url: str | None = None
    # Context window requested from Ollama for every call (its default is smaller than a grounded
    # prompt and it truncates silently). Memory grows with it (KV cache).
    llm_ollama_num_ctx: Annotated[int, Field(ge=2048, le=131_072)] = 8192
    # Inference threads requested from Ollama for every call (M7.2 F-7). Unset = not sent, Ollama
    # decides. Ollama sizes its runner from the host's CPU count, not the container's cpuset: on a
    # 24-CPU host pinned to 2 CPUs it starts 12 threads and every call times out. Set it to the
    # number of CPUs Ollama may use. Every service must send the same value: a different value
    # makes Ollama reload the model.
    llm_ollama_num_thread: Annotated[int | None, Field(ge=1, le=256)] = None

    # --- Document ingestion (G2.2; ADR-0025). Characters of normalized text per chunk and
    # the overlap between neighbouring chunks (at most half a chunk). A document keeps the
    # values its first attempt used, so changing them affects new documents only.
    ingest_chunk_size: Annotated[int, Field(ge=200, le=8000)] = 1200
    ingest_chunk_overlap: Annotated[int, Field(ge=0, le=4000)] = 150
    # Chunks indexed per task (G3.5 C; ADR-0038). A document with more chunks is indexed in
    # ranges of this size, one task each, chained on the ingest_bulk queue and checkpointed, so a
    # small upload waits at most one range behind a large one and a retry resumes at the last
    # checkpoint. 512 chunks take about 25 s on the workstation at 4 threads.
    ingest_range_chunks: Annotated[int, Field(ge=64, le=100_000)] = 512

    # --- Shadow judge (G3.5 follow-up; ADR-0040). Unset = no judge (the default). When set on the
    # ingest-worker (which publishes the task) and on the general worker (which runs it), every
    # document that becomes ready is also shown, sentence by sentence, to this LOCAL
    # standard-tier model alias, and one counts-only verdict row is recorded. Shadow only: a
    # verdict never changes a document, its trust level or any answer. The alias must name a
    # local (ollama or fake), standard-tier route in NEXUS_LLM_MODELS_FILE; anything else is
    # refused at the first call and logged.
    judge_model_alias: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,63}$")
    # Wall-clock limit for judging one document (all its batches). On timeout nothing is recorded
    # and the document can be judged again later.
    judge_timeout_seconds: Annotated[float, Field(ge=5, le=1800)] = 300

    # --- Embeddings (G2.3; ADR-0026). Set only on the processes that embed: the api (queries)
    # and the dedicated ingest-worker (documents). The model and batch size (8) are fixed in
    # code. The cache is filled once by `nexus embedding-model pull`; runtime processes only read
    # it and never download.
    embedding_provider: EmbeddingProvider | None = None
    embedding_cache_dir: Path | None = None
    # ONNX Runtime threads per inference (G3.5 C). Always explicit (the runtime default sizes its
    # pool from every host CPU, erratic inside a CPU-limited container). 4 is the measured default;
    # 8 was 1.5x faster on the 16-thread workstation with the same memory. Not validated on the
    # laptop: raise it only after measuring on the target host.
    embedding_threads: Annotated[int, Field(ge=1, le=32)] = 4

    # --- Document question answering (G2.4; ADR-0027), api only.
    # The model alias (from NEXUS_LLM_MODELS_FILE) used for answers when a request names none.
    # Unset and not named = retrieval only: excerpts and citations, no generated answer.
    rag_model_alias: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,63}$")
    # Characters of retrieved chunk text sent to the model per question (whole chunks only).
    rag_context_max_chars: Annotated[int, Field(ge=2000, le=48_000)] = 12_000
    # Output cap requested for an answer (the route's own cap still applies).
    rag_max_output_tokens: Annotated[int, Field(ge=16, le=8192)] = 512
    # Chunks scoring below this cosine similarity are not used. 0 = no score filter (default): in
    # the G2.5 evaluation relevant and irrelevant scores overlap (weakest best-relevant 0.600,
    # strongest unanswerable 0.614), so no threshold is defensible yet (ADR-0028).
    rag_min_score: Annotated[float, Field(ge=-1.0, le=1.0)] = 0.0
    # G3.5 B1: one deterministic follow-up search per question from the best passage's bridging
    # sentence (documents/retrieval.py). Since the G3.5 follow-up its results are added after the
    # first search's `limit` results (at most three extra), never in place of them. On by default;
    # false restores the single search.
    rag_second_hop: bool = True
    # G3.5 follow-up: PostgreSQL full-text search for the question's exact words (names,
    # identifiers), adding passages of documents the vector search missed (migration
    # 0019). On by default; false restores vector search only.
    rag_lexical: bool = True
    # Sampling temperature for answers (G2.6), sent only to routes that accept one
    # (`temperature = true` in the models file). Unset = the provider's default. 0 makes answers
    # as repeatable as the provider allows (evaluations use it).
    rag_temperature: Annotated[float | None, Field(ge=0.0, le=2.0)] = None

    # --- Authentication & sessions (M1; ADR-0012, plan §18.9)
    # Self-signup is OFF unless explicitly enabled (local .env enables it).
    signup_enabled: bool = False
    # Secure cookies are mandatory when deployed; may be disabled only for plain-HTTP local tools.
    auth_cookie_secure: bool = True
    # Origin allowlist for the CSRF check on refresh/logout (comma-separated).
    auth_allowed_origins: Annotated[tuple[str, ...], NoDecode] = ()
    # Current CSRF HMAC secret (signs all new tokens); previous secrets only validate (rotation).
    csrf_secret: SecretStr
    csrf_previous_secrets: Annotated[tuple[SecretStr, ...], NoDecode] = ()
    # Ed25519 signing key (base64 PKCS#8 PEM), its key id, and previous public keys still accepted
    # for verification during rotation: JSON object {"kid": "<base64 PEM public key>"}.
    jwt_signing_key: SecretStr
    jwt_key_id: str
    jwt_previous_public_keys: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict)
    jwt_issuer: str = Field(default="nexus", min_length=1, max_length=128)
    jwt_audience: str = Field(default="nexus-api", min_length=1, max_length=128)
    access_token_ttl_seconds: Annotated[int, Field(ge=60, le=3600)] = 900
    refresh_token_ttl_seconds: Annotated[int, Field(ge=300, le=7_776_000)] = 604_800
    session_max_age_seconds: Annotated[int, Field(ge=300, le=31_536_000)] = 2_592_000
    invitation_ttl_seconds: Annotated[int, Field(ge=3600, le=2_592_000)] = 604_800

    # --- Rate limiting (fail-closed, Redis; plan §18.7, U3: throttling, never account lockout)
    # Any login attempt from one IP (stops one source spraying many accounts).
    rate_limit_login_ip_per_minute: PositiveInt = 30
    # Failures per (email, IP) pair before progressive delays start; the window resets the pair.
    rate_limit_login_pair_free_failures: PositiveInt = 5
    rate_limit_login_pair_window_seconds: PositiveInt = 900
    # Failures per email across ALL IPs before a short, capped soft throttle (distributed attacks).
    rate_limit_login_email_failures_per_hour: PositiveInt = 50
    rate_limit_login_email_max_delay_seconds: PositiveInt = 60
    # Cap for progressive delays (2^n seconds) on a single (email, IP) pair.
    rate_limit_max_delay_seconds: PositiveInt = 300
    rate_limit_signup_per_hour: PositiveInt = 5
    # Invitation acceptance attempts per client IP per window (plan §18.7: 10 per 15 minutes).
    rate_limit_invitation_accept_per_window: PositiveInt = 10
    rate_limit_invitation_accept_window_seconds: PositiveInt = 900
    # Retry-After returned when Redis is unavailable (requests are rejected with 503).
    rate_limit_unavailable_retry_after_seconds: PositiveInt = 30

    @field_validator(
        "retention_ledger_bucket", "retention_ledger_endpoint_url", "retention_ledger_region",
        "retention_ledger_access_key_id", "retention_ledger_secret_access_key", mode="before",
    )  # fmt: skip
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        # Compose passes an unset optional variable as "": treat it as not configured.
        return None if value == "" else value

    @field_validator("auth_allowed_origins", mode="before")
    @classmethod
    def _parse_origins(cls, value: Any) -> Any:
        return _split_csv(value)

    @field_validator("csrf_previous_secrets", mode="before")
    @classmethod
    def _parse_previous_secrets(cls, value: Any) -> Any:
        return _split_csv(value)

    @field_validator("jwt_previous_public_keys", mode="before")
    @classmethod
    def _parse_previous_keys(cls, value: Any) -> Any:
        if isinstance(value, str):
            if not value.strip():
                return {}
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                raise ValueError("NEXUS_JWT_PREVIOUS_PUBLIC_KEYS must be a JSON object") from None
        return value

    @field_validator("auth_allowed_origins")
    @classmethod
    def _validate_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for origin in value:
            if not _ORIGIN_RE.match(origin):
                raise ValueError(
                    f"invalid origin {origin!r}: expected scheme://host[:port] without path"
                )
        return value

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if (self.s3_access_key_id is None) != (self.s3_secret_access_key is None):
            msg = "NEXUS_S3_ACCESS_KEY_ID and NEXUS_S3_SECRET_ACCESS_KEY must be set together"
            raise ValueError(msg)
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("NEXUS_DATABASE_URL must use the postgresql+asyncpg:// driver")
        purge = self.purge_database_url
        if purge is not None and not purge.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("NEXUS_PURGE_DATABASE_URL must use the postgresql+asyncpg:// driver")
        if self.is_deployed and self.log_format is not LogFormat.JSON:
            raise ValueError("NEXUS_LOG_FORMAT must be 'json' in staging/production")
        self._validate_auth()
        self._validate_retention_ledger()
        self._validate_qdrant()
        self._validate_llm()
        self._validate_embedding()
        if self.ingest_chunk_overlap * 2 > self.ingest_chunk_size:
            raise ValueError(
                "NEXUS_INGEST_CHUNK_OVERLAP must be at most half of NEXUS_INGEST_CHUNK_SIZE"
            )
        return self

    def _validate_retention_ledger(self) -> None:
        """The deletion ledger's storage (final follow-up). Messages never echo secrets."""
        key, secret = self.retention_ledger_access_key_id, self.retention_ledger_secret_access_key
        if (key is None) != (secret is None):
            raise ValueError(
                "NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID and _SECRET_ACCESS_KEY must be set together"
            )
        # A deployed purge process (it holds the purge role) must have an independent ledger.
        if not self.is_deployed or (
            self.purge_database_url is None and self.retention_ledger_bucket is None
        ):
            return
        problem = ledger_independence_problem(self)
        if problem is not None:
            raise ValueError(problem)

    def _validate_llm(self) -> None:
        if self.llm_ollama_url is not None and not _OLLAMA_URL_RE.fullmatch(self.llm_ollama_url):
            raise ValueError(
                "NEXUS_LLM_OLLAMA_URL must be http://ollama, http://localhost, http://127.0.0.1 or "
                "http://[::1] with an optional port and nothing else (ADR-0030)"
            )
        # Messages name the variable but never echo the key.
        for name in ("groq", "gemini"):
            var = f"NEXUS_LLM_{name.upper()}"
            key: SecretStr | None = getattr(self, f"llm_{name}_api_key")
            if key is not None and len(key.get_secret_value().encode()) < MIN_LLM_KEY_BYTES:
                raise ValueError(f"{var}_API_KEY must be at least {MIN_LLM_KEY_BYTES} bytes")
        if self.edge_key is not None and len(self.edge_key.get_secret_value().encode()) < 32:
            raise ValueError("NEXUS_EDGE_KEY must be at least 32 bytes")

    def _validate_embedding(self) -> None:
        provider = self.embedding_provider
        if provider is EmbeddingProvider.FAKE and self.is_deployed:
            raise ValueError("NEXUS_EMBEDDING_PROVIDER=fake is not allowed in staging/production")
        if provider is EmbeddingProvider.FASTEMBED:
            if self.embedding_cache_dir is None:
                raise ValueError(
                    "NEXUS_EMBEDDING_PROVIDER=fastembed requires NEXUS_EMBEDDING_CACHE_DIR"
                )
            if not self.embedding_cache_dir.is_absolute():
                raise ValueError("NEXUS_EMBEDDING_CACHE_DIR must be an absolute path")
        elif self.embedding_cache_dir is not None:
            raise ValueError(
                "NEXUS_EMBEDDING_CACHE_DIR is only used with NEXUS_EMBEDDING_PROVIDER=fastembed"
            )

    def _validate_qdrant(self) -> None:
        # Messages name the variable but never echo the key.
        if self.qdrant_url is None:
            if self.qdrant_api_key is not None or self.qdrant_access is not None:
                raise ValueError(
                    "NEXUS_QDRANT_API_KEY and NEXUS_QDRANT_ACCESS require NEXUS_QDRANT_URL"
                )
            return
        match = _QDRANT_URL_RE.match(self.qdrant_url)
        if match is None:
            raise ValueError(
                "NEXUS_QDRANT_URL must be http(s)://host[:port] (no credentials, path or query)"
            )
        if self.is_deployed and match.group(1) != "https":
            raise ValueError("NEXUS_QDRANT_URL must use https in staging/production")
        if self.qdrant_api_key is None or self.qdrant_access is None:
            raise ValueError(
                "NEXUS_QDRANT_URL requires NEXUS_QDRANT_API_KEY and NEXUS_QDRANT_ACCESS"
            )
        if len(self.qdrant_api_key.get_secret_value().encode()) < MIN_QDRANT_KEY_BYTES:
            raise ValueError(f"NEXUS_QDRANT_API_KEY must be at least {MIN_QDRANT_KEY_BYTES} bytes")

    def require_qdrant_access(self, expected: QdrantAccess, *, process: str) -> None:
        """Refuse to start a process holding a Qdrant key declared for another role.

        Catches mis-wired configuration only; it cannot prove the key's real permission.
        """
        if self.qdrant_url is not None and self.qdrant_access is not expected:
            declared = self.qdrant_access.value if self.qdrant_access else "unset"
            raise ConfigurationError(
                f"NEXUS_QDRANT_ACCESS is {declared!r}, but the {process} process requires "
                f"{expected.value!r} (ADR-0022)"
            )

    def _validate_auth(self) -> None:
        # Messages name the variable but never echo secret values.
        self._validate_csrf_secrets()
        self._validate_jwt_keys()
        if self.refresh_token_ttl_seconds <= self.access_token_ttl_seconds:
            raise ValueError("refresh token TTL must exceed access token TTL")
        if self.session_max_age_seconds < self.refresh_token_ttl_seconds:
            raise ValueError("session max age must be >= refresh token TTL")
        if self.is_deployed:
            if not self.auth_cookie_secure:
                raise ValueError("NEXUS_AUTH_COOKIE_SECURE must be true in staging/production")
            if any(o.startswith("http://") for o in self.auth_allowed_origins):
                raise ValueError("NEXUS_AUTH_ALLOWED_ORIGINS must use https in staging/production")

    def _validate_csrf_secrets(self) -> None:
        current = self.csrf_secret.get_secret_value()
        if len(current.encode()) < MIN_SECRET_BYTES:
            raise ValueError(f"NEXUS_CSRF_SECRET must be at least {MIN_SECRET_BYTES} bytes")
        if len(self.csrf_previous_secrets) > MAX_PREVIOUS_SECRETS:
            raise ValueError(f"at most {MAX_PREVIOUS_SECRETS} NEXUS_CSRF_PREVIOUS_SECRETS allowed")
        for previous in self.csrf_previous_secrets:
            raw = previous.get_secret_value()
            if len(raw.encode()) < MIN_SECRET_BYTES:
                raise ValueError(
                    f"each NEXUS_CSRF_PREVIOUS_SECRETS entry must be >= {MIN_SECRET_BYTES} bytes"
                )
            if raw == current:
                raise ValueError("NEXUS_CSRF_PREVIOUS_SECRETS must not contain the current secret")

    def _validate_jwt_keys(self) -> None:
        try:
            validate_kid(self.jwt_key_id)
            load_ed25519_private_key(self.jwt_signing_key.get_secret_value())
            for kid, public_key in self.jwt_previous_public_keys.items():
                validate_kid(kid)
                load_ed25519_public_key(public_key)
        except KeyFormatError as exc:
            raise ValueError(str(exc)) from None
        if self.jwt_key_id in self.jwt_previous_public_keys:
            raise ValueError("NEXUS_JWT_PREVIOUS_PUBLIC_KEYS must not contain the active key id")

    @property
    def is_deployed(self) -> bool:
        return self.env in {Environment.STAGING, Environment.PRODUCTION}


def _netloc(url: str) -> str:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{(parts.hostname or '').lower()}:{port}"


def _aws_s3_hosts(region: str) -> set[str]:
    return {
        "s3.amazonaws.com:443",
        f"s3.{region}.amazonaws.com:443",
        f"s3-{region}.amazonaws.com:443",
        f"s3.dualstack.{region}.amazonaws.com:443",
    }


def ledger_independence_problem(settings: Settings) -> str | None:  # noqa: PLR0911 - one reason each
    """Why the deletion ledger's storage is NOT an independent failure domain from the document
    storage, or None. Required in staging/production (startup validation); a separate bucket on
    the same storage server is not independent and is refused."""
    if not settings.retention_ledger_bucket:
        return "NEXUS_RETENTION_LEDGER_BUCKET is required for the retention worker"
    if settings.retention_ledger_bucket == settings.s3_bucket:
        return "the deletion ledger needs its own bucket"
    key = settings.retention_ledger_access_key_id
    if key is None or settings.retention_ledger_secret_access_key is None:
        return "NEXUS_RETENTION_LEDGER_ACCESS_KEY_ID and _SECRET_ACCESS_KEY are required"
    app_key = settings.s3_access_key_id
    if app_key is not None and app_key.get_secret_value() == key.get_secret_value():
        return "the deletion ledger needs its own credentials"
    endpoint = settings.retention_ledger_endpoint_url
    if not endpoint:
        return (
            "NEXUS_RETENTION_LEDGER_ENDPOINT_URL must be set explicitly in staging/production: "
            "the ledger never falls back to the document storage endpoint"
        )
    if urlsplit(endpoint).scheme != "https" or not urlsplit(endpoint).hostname:
        return "NEXUS_RETENTION_LEDGER_ENDPOINT_URL must be an https:// URL in staging/production"
    document_hosts = {
        _netloc(url) for url in (settings.s3_endpoint_url, settings.s3_public_endpoint_url) if url
    }
    if settings.s3_endpoint_url is None:  # documents on AWS S3's default endpoint
        document_hosts |= _aws_s3_hosts(settings.s3_region)
    if _netloc(endpoint) in document_hosts:
        return (
            "NEXUS_RETENTION_LEDGER_ENDPOINT_URL points at the document storage endpoint: a "
            "separate bucket on the same storage server is not an independent failure domain"
        )
    return None


class MigrationSettings(BaseSettings):
    """Minimal settings for the `migrate` job: it needs only the owner-role database URL, not
    Redis/broker/storage configuration."""

    model_config = SettingsConfigDict(
        env_prefix="NEXUS_", env_file=ENV_FILES, env_file_encoding="utf-8", extra="ignore"
    )

    database_migration_url: SecretStr
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    log_format: LogFormat = LogFormat.JSON

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if not self.database_migration_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError(
                "NEXUS_DATABASE_MIGRATION_URL must use the postgresql+asyncpg:// driver"
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton (read once from the environment)."""
    return Settings()  # required fields come from the environment
