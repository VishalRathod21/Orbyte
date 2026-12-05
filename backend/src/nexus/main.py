"""FastAPI application factory.

Migrations are NEVER run here; they run as a separate one-off job (``nexus migrate``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from nexus import __version__
from nexus.api import health
from nexus.api import metrics as metrics_router
from nexus.api import v1 as api_v1
from nexus.api.errors import install_error_handlers
from nexus.api.metrics import queue_depths
from nexus.api.middleware import EdgeKeyMiddleware, RequestContextMiddleware
from nexus.core.config import QdrantAccess, Settings, get_settings
from nexus.core.container import Container
from nexus.core.logging import configure_logging, get_logger
from nexus.core.metrics import REGISTRY
from nexus.modules.admin import router as admin_router
from nexus.modules.agents import router as agents_router
from nexus.modules.agents.service import AgentService
from nexus.modules.approvals import router as approvals_router
from nexus.modules.approvals.service import ApprovalService
from nexus.modules.audit import router as audit_router
from nexus.modules.audit.query import AuditQueryService
from nexus.modules.conversations import router as conversations_router
from nexus.modules.conversations.service import ConversationService
from nexus.modules.documents import router as documents_router
from nexus.modules.documents.embeddings import build_embedder
from nexus.modules.documents.retrieval import ChunkRetriever
from nexus.modules.documents.service import DocumentService
from nexus.modules.evaluations import router as evaluations_router
from nexus.modules.evaluations.service import EvaluationService
from nexus.modules.gateway import router as gateway_router
from nexus.modules.gateway.service import build_gateway_service
from nexus.modules.identity import router as identity_router
from nexus.modules.identity.management import ManagementService
from nexus.modules.identity.service import build_identity_service
from nexus.modules.rag import router as rag_router
from nexus.modules.rag.service import RagService
from nexus.modules.retention import router as retention_router
from nexus.modules.retention.settings import RetentionSettingsService
from nexus.modules.tools import router as tools_router
from nexus.modules.tools.registry import new_client as new_tool_client
from nexus.modules.tools.servers import load_servers_file
from nexus.modules.tools.service import ToolService
from nexus.tasks.agents import CeleryAgentDispatcher, CeleryApprovalResumer
from nexus.tasks.app import WORK_QUEUES, create_celery_app
from nexus.tasks.documents import CeleryDocumentDispatcher
from nexus.tasks.evaluations import CeleryEvaluationDispatcher

ContainerFactory = Callable[[Settings], Awaitable[Container]]
log = get_logger(__name__)


def create_app(  # noqa: PLR0915 - the app's wiring, in one place
    settings: Settings | None = None,
    *,
    container_factory: ContainerFactory = Container.create,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    # Request handling never holds the Qdrant admin key (ADR-0022): refuse before serving.
    settings.require_qdrant_access(QdrantAccess.READ_ONLY, process="api")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        container = await container_factory(settings)
        app.state.container = container
        if isinstance(container, Container):  # unit tests inject lightweight fakes
            # Built at startup so JWT/CSRF/Argon2 configuration problems fail fast.
            app.state.identity = build_identity_service(container)
            app.state.management = ManagementService(app.state.identity)
            app.state.audit_query = AuditQueryService(container.db)
            # Publishes tenant tasks only; the API never consumes or runs them (G2.2).
            app.state.task_publisher = create_celery_app(settings)
            # Phase 4: ready messages per work queue, read from the broker at scrape time.
            publisher = app.state.task_publisher
            REGISTRY.gauge(
                "nexus_queue_messages_ready",
                "Messages waiting in each work queue (read from the broker when scraped).",
                ("queue",),
                collect=lambda: queue_depths(publisher, WORK_QUEUES),
            )
            # Milestone 4.1: workspace retention settings (owners edit, within platform limits).
            app.state.retention = RetentionSettingsService(container.db, app.state.identity.audit)
            app.state.documents = DocumentService(
                container.db,
                container.storage,
                app.state.identity.audit,
                dispatcher=CeleryDocumentDispatcher(app.state.task_publisher),
                vectors=container.vectors,  # read-only key: index status counts (G2.9)
            )
            try:
                # Query embedding (G2.3, ADR-0026): built here, loaded on the first query, then
                # reused. Uses the read-only vector store.
                embedder = build_embedder(settings)
                app.state.retriever = (
                    ChunkRetriever(container.db, container.vectors, embedder)
                    if embedder is not None and container.vectors is not None
                    else None
                )
                # Reads the operator's model routes file: a bad file fails startup, not a request.
                app.state.gateway = build_gateway_service(settings, container.db, container.redis)
                # Document question answering (G2.4): the retriever above + the gateway.
                app.state.rag = RagService(
                    app.state.retriever,
                    app.state.gateway,
                    default_model=settings.rag_model_alias,
                    context_max_chars=settings.rag_context_max_chars,
                    max_output_tokens=settings.rag_max_output_tokens,
                    min_score=settings.rag_min_score,
                    temperature=settings.rag_temperature,
                    second_hop=settings.rag_second_hop,
                    lexical=settings.rag_lexical,
                )
                # Saved conversations (Phase 3, ADR-0042): the same answering, with history.
                app.state.conversations = ConversationService(
                    container.db, app.state.rag, app.state.identity.audit
                )
                _install_agents_and_tools(app, container, settings)
            except BaseException:
                await container.aclose()
                raise
        log.info("api_started", env=settings.env.value, version=__version__)
        try:
            yield
        finally:
            await _close_tools(app)
            if (gateway := getattr(app.state, "gateway", None)) is not None:
                await gateway.aclose()
            if (publisher := getattr(app.state, "task_publisher", None)) is not None:
                publisher.close()
            await container.aclose()
            log.info("api_stopped")

    app = FastAPI(
        title="Nexus AI",
        version=__version__,
        lifespan=lifespan,
        docs_url=None if settings.is_deployed else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_deployed else "/openapi.json",
    )
    # Added first, so it runs inside the request context: a refusal still gets a request id
    # and an access-log line.
    if settings.edge_key is not None:
        app.add_middleware(EdgeKeyMiddleware, key=settings.edge_key.get_secret_value())
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics_router.router)
    app.include_router(api_v1.router)
    identity_router.install(app)
    audit_router.install(app)
    gateway_router.install(app)
    documents_router.install(app)
    rag_router.install(app)
    conversations_router.install(app)
    retention_router.install(app)
    _install_agent_routers(app)
    return app


def _install_agents_and_tools(app: FastAPI, container: Container, settings: Settings) -> None:
    """Tools (Phase 6, ADR-0045) from operator-declared MCP servers only (a bad servers file
    fails startup, not a request), and agents (Phase 5, ADR-0044), defined and started here and
    executed by the agent-worker. Runs need document search, so they are refused without it."""
    tool_servers = load_servers_file(settings.mcp_servers_file, deployed=settings.is_deployed)
    app.state.tools = ToolService(
        container.db, app.state.identity.audit, tool_servers, new_tool_client()
    )
    app.state.agents = AgentService(
        container.db,
        app.state.identity.audit,
        app.state.gateway,
        dispatch=CeleryAgentDispatcher(app.state.task_publisher),
        retrieval_available=app.state.retriever is not None,
        default_model=settings.rag_model_alias,
        max_active_runs=settings.agent_max_active_runs_per_workspace,
        servers=tool_servers,
    )
    # Approvals (Phase 7, ADR-0046): a decision resumes the run in the agent-worker.
    app.state.approvals = ApprovalService(
        container.db, app.state.identity.audit,
        resume=CeleryApprovalResumer(app.state.task_publisher),
    )  # fmt: skip
    # Evaluations (Phase 8, ADR-0047): executed by the agent-worker.
    app.state.evaluations = EvaluationService(
        container.db, app.state.identity.audit, app.state.gateway,
        dispatch=CeleryEvaluationDispatcher(app.state.task_publisher),
        retrieval_available=app.state.retriever is not None,
        default_model=settings.rag_model_alias,
    )  # fmt: skip


async def _close_tools(app: FastAPI) -> None:
    if (tools := getattr(app.state, "tools", None)) is not None:
        await tools.client.aclose()


def _install_agent_routers(app: FastAPI) -> None:
    """Agents (Phase 5), tools (Phase 6), approvals (Phase 7) and evaluations (Phase 8)."""
    agents_router.install(app)
    tools_router.install(app)
    approvals_router.install(app)
    evaluations_router.install(app)
    admin_router.install(app)
