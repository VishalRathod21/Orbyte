"""RFC 9457 problem-details error responses."""

from __future__ import annotations

import socket
from http import HTTPStatus
from typing import Any, cast

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from nexus.core.logging import get_logger

PROBLEM_JSON = "application/problem+json"
log = get_logger(__name__)


def problem(
    status: int, *, detail: str | None = None, type_: str = "about:blank", **extra: Any
) -> JSONResponse:
    body: dict[str, Any] = {"type": type_, "title": HTTPStatus(status).phrase, "status": status}
    if detail:
        body["detail"] = detail
    body.update(extra)
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON)


async def _http_exception(_: Request, exc: Exception) -> JSONResponse:
    http_exc = cast(StarletteHTTPException, exc)  # registered only for this type
    detail = str(http_exc.detail) if http_exc.detail else None
    return problem(http_exc.status_code, detail=detail)


async def _validation_exception(_: Request, exc: Exception) -> JSONResponse:
    exc = cast(RequestValidationError, exc)  # registered only for this type
    errors = [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg"), "type": e.get("type")}
        for e in exc.errors()
    ]
    return problem(422, detail="Request validation failed", errors=errors)


CLIENT_CLOSED_REQUEST = 499  # the client went away before sending its request (nginx's code)


async def _client_disconnect(request: Request, _: Exception) -> Response:
    """The client closed the connection while its request body was still being read, for
    example a cancelled upload. Nobody is left to answer, and it is not a server fault: it
    must not be logged as an unhandled exception or counted as a 5xx (Milestone 6)."""
    log.info("client_disconnected", path=request.url.path)
    return Response(status_code=CLIENT_CLOSED_REQUEST)


# The database (or another backing service) cannot be reached right now: it is restarting,
# failing over, stopped or refusing connections. That is a temporary condition of a
# dependency, not a fault in the request handler: answer 503 with Retry-After so clients and
# proxies retry, instead of a 500 logged as an unhandled exception (Milestone 6: seen for a
# request made while PostgreSQL restarted).
#
# These arrive unwrapped when a connection cannot be opened. An error on a connection already
# in use arrives wrapped in SQLAlchemy's DBAPIError instead: see _database_error.
DATABASE_UNAVAILABLE: tuple[type[Exception], ...] = (
    asyncpg.CannotConnectNowError,  # "the database system is starting up / shutting down"
    asyncpg.AdminShutdownError,  # the server ended this connection (restart, failover)
    asyncpg.CrashShutdownError,
    asyncpg.TooManyConnectionsError,
    asyncpg.PostgresConnectionError,  # connection failure, connection does not exist
    ConnectionError,  # refused, reset, aborted, broken pipe
    socket.gaierror,  # the host name does not resolve (the service is stopped or not yet up)
)
RETRY_AFTER_SECONDS = 5


async def _database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    log.warning("dependency_unavailable", path=request.url.path, exc_type=type(exc).__name__)
    response = problem(
        503, detail="The service is temporarily unavailable", code="service_unavailable"
    )
    response.headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
    return response


async def _database_error(request: Request, exc: Exception) -> JSONResponse:
    """A database error on a connection in use. Only a lost connection is "temporarily
    unavailable": SQLAlchemy marks it (``connection_invalidated``), or the driver error
    underneath is one of DATABASE_UNAVAILABLE. Everything else (a denied or malformed statement,
    a deadlock, a timeout, the driver used wrongly) is a fault and stays a logged 500; the
    error class alone does not tell them apart."""
    db_exc = cast(DBAPIError, exc)  # registered only for this type
    driver_error = getattr(db_exc.orig, "__cause__", None) or db_exc.orig
    if db_exc.connection_invalidated or isinstance(driver_error, DATABASE_UNAVAILABLE):
        return await _database_unavailable(request, exc)
    return await _unhandled_exception(request, exc)


async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled_exception", path=request.url.path, exc_type=type(exc).__name__)
    return problem(500, detail="An unexpected error occurred")


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _http_exception)
    app.add_exception_handler(RequestValidationError, _validation_exception)
    app.add_exception_handler(ClientDisconnect, _client_disconnect)
    for unavailable in DATABASE_UNAVAILABLE:
        app.add_exception_handler(unavailable, _database_unavailable)
    app.add_exception_handler(DBAPIError, _database_error)
    app.add_exception_handler(Exception, _unhandled_exception)
