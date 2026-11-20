"""FastAPI application factory.

Migrations are NEVER run here; they run as a separate one-off job (``nexus migrate``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from nexus import __version__
from nexus.api import health
from nexus.api import v1 as api_v1
from nexus.api.errors import install_error_handlers
from nexus.api.middleware import RequestContextMiddleware
from nexus.core.config import Settings, get_settings
from nexus.core.container import Container
from nexus.core.logging import configure_logging, get_logger

ContainerFactory = Callable[[Settings], Awaitable[Container]]
log = get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    container_factory: ContainerFactory = Container.create,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        container = await container_factory(settings)
        app.state.container = container
        log.info("api_started", env=settings.env.value, version=__version__)
        try:
            yield
        finally:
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
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(api_v1.router)
    return app
