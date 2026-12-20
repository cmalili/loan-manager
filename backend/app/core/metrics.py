"""Prometheus metrics for the API.

Every request is counted and timed by its route template (for example
``/api/v1/borrowers/{borrower_id}``), never by its raw path, so labels carry
no IDs or other data and their number stays small. The client library adds
the process's own metrics (CPU, memory, open files).

The metrics are served on their own port (``METRICS_PORT``), never on the
API's port: a reverse proxy in front of the API can't expose them by
accident. Without ``METRICS_PORT`` (the default) nothing is served. They
listen on ``METRICS_ADDR``, 127.0.0.1 unless set: a container sets it to all
of its interfaces so Prometheus can reach it over a Docker network, without
publishing the port. Staging does both (docs/ops/monitoring.md).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

from prometheus_client import Counter, Histogram, start_http_server
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger(__name__)

REQUESTS = Counter(
    "loan_manager_http_requests",
    "HTTP requests the API answered, by method, route template and status code.",
    ["method", "route", "status"],
)
DURATION = Histogram(
    "loan_manager_http_request_duration_seconds",
    "Time the API took to answer a request, by method and route template.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

# Requests that matched no route (scans, typos) share one label value.
UNMATCHED = "unmatched"
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

_served_on: int | None = None


def route_template(request: Request) -> str:
    """The matched route's template, or ``unmatched``."""

    path = getattr(request.scope.get("route"), "path", None)
    return path if isinstance(path, str) else UNMATCHED


async def record_request(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """HTTP middleware: count and time each request once it's answered."""

    start = time.perf_counter()
    status = 500  # an unhandled error becomes a 500 further out
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        method = request.method if request.method in METHODS else "other"
        route = route_template(request)
        REQUESTS.labels(method, route, str(status)).inc()
        DURATION.labels(method, route).observe(time.perf_counter() - start)


def serve_metrics(port: int | None, addr: str) -> None:
    """Serve /metrics on ``addr``:``port``, once per process."""

    global _served_on
    if port is None or _served_on is not None:
        return
    start_http_server(port, addr=addr)
    _served_on = port
    logger.info("Serving Prometheus metrics on %s:%s", addr, port)
