"""``GET /metrics``: Prometheus scrape endpoint of an API process (Phase 4, ADR-0043).

Not under ``/v1`` and not proxied by the web server (it forwards ``/v1/``, ``/readyz`` and
``/.well-known/`` only), so it is reachable on the internal network alone. On top of that:

* with ``NEXUS_METRICS_TOKEN`` set, a scrape must send ``Authorization: Bearer <token>``;
* in a deployed environment (staging, production) **without** a token the endpoint answers 404,
  so it is never open by accident;
* locally without a token it is open (development convenience).

The body holds counters, gauges and histograms with closed label sets: no tenant or user ids,
no document names, no content (see ``nexus.core.metrics``).
"""

from __future__ import annotations

import asyncio
import hmac
from typing import Any

from fastapi import APIRouter, Request, Response

from nexus.core.logging import get_logger
from nexus.core.metrics import REGISTRY

log = get_logger(__name__)
router = APIRouter(tags=["ops"], include_in_schema=False)
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
QUEUE_TIMEOUT_SECONDS = 2.0


def queue_depths(celery_app: Any, queues: tuple[str, ...]) -> dict[tuple[str, ...], float]:
    """Ready messages per work queue (passive declare: nothing is created). Blocking I/O."""
    depths: dict[tuple[str, ...], float] = {}
    with celery_app.connection_for_read() as connection:
        connection.ensure_connection(max_retries=1, timeout=QUEUE_TIMEOUT_SECONDS)
        for name in queues:
            # One channel per queue: a failed passive declare closes its channel in AMQP, which
            # would otherwise hide every queue after the first missing one.
            channel = connection.channel()
            try:
                _, count, _ = channel.queue_declare(queue=name, passive=True)
            except Exception as exc:  # a queue that doesn't exist yet has no depth
                log.debug("metrics_queue_unavailable", queue=name, exc_type=type(exc).__name__)
                continue
            finally:
                try:
                    channel.close()
                except Exception as exc:  # already closed by the broker after a failure
                    log.debug("metrics_channel_close_failed", exc_type=type(exc).__name__)
            depths[(name,)] = float(count)
    return depths


@router.get("/metrics")
async def metrics(request: Request) -> Response:
    settings = request.app.state.container.settings
    token = settings.metrics_token
    if token is None:
        if settings.is_deployed:
            return Response(status_code=404)
    else:
        supplied = request.headers.get("authorization", "")
        expected = f"Bearer {token.get_secret_value()}"
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
    # Collectors (queue depth) may block on the network: render off the event loop, bounded.
    try:
        body = await asyncio.wait_for(asyncio.to_thread(REGISTRY.render), timeout=5)
    except TimeoutError:
        log.warning("metrics_render_timeout")
        return Response(status_code=503)
    return Response(body, media_type=CONTENT_TYPE, headers={"Cache-Control": "no-store"})
