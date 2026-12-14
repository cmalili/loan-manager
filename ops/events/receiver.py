"""The webhook receiver: GitHub deliveries in, events into the queue.

It listens on 127.0.0.1 only. The relay (`gh webhook forward`, run by
Christopher) brings GitHub's deliveries here unchanged, so the signature still
covers the exact bytes GitHub sent:

- X-Hub-Signature-256 must be the HMAC-SHA256 of the raw body with the shared
  secret; anything else gets 401 and an audit line. A forged "master is
  green" can't get in (threat T11), and neither can a web page that posts to
  127.0.0.1 from Christopher's browser.
- Bodies over 5 MB, and anything that isn't JSON, are refused before parsing.
- The events say only what happened (PR 11 has head abc..., run 123 failed);
  agents re-check the facts with GitHub through the servers before acting.
- If the store is down, GitHub gets a 503 (a failed delivery), and the poller
  picks the change up later.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.settings import private_file_problem
from ops.common.store import Store, StoreError
from ops.events.config import EventsSettings
from ops.events.model import from_github
from ops.events.queue import enqueue

logger = logging.getLogger(__name__)

MAX_BODY = 5 * 1024 * 1024
MIN_SECRET = 20
_DELIVERY_CHARS = 64


def signature_ok(secret: bytes, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header.encode())


def read_secret(settings: EventsSettings) -> bytes:
    problem = private_file_problem(settings.secret_file, "LM_OPS_EVENTS_SECRET_FILE")
    if problem:
        raise ValueError(problem)
    secret = settings.secret_file.read_text(encoding="utf-8").strip()
    if len(secret) < MIN_SECRET:
        raise ValueError(
            f"LM_OPS_EVENTS_SECRET_FILE: the secret is shorter than {MIN_SECRET} characters"
        )
    return secret.encode()


async def _body(request: Request) -> bytes | None:
    """The raw body, or None if it's over the limit."""
    size = int(request.headers.get("content-length") or 0)
    if size > MAX_BODY:
        return None
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def build_app(
    settings: EventsSettings,
    secret: bytes,
    store: Store,
    audit: AuditLog,
    monitor: SecurityMonitor | None = None,
) -> Starlette:
    def rejected(reason: str, delivery: str, status: int) -> JSONResponse:
        audit.write(
            {"event": "webhook_rejected", "reason": reason, "delivery": delivery}
        )
        if monitor is not None and status == 401:
            monitor.record("webhook_rejected", None)
        return JSONResponse({"error": reason}, status_code=status)

    async def github(request: Request) -> JSONResponse:
        delivery = (request.headers.get("x-github-delivery") or "")[:_DELIVERY_CHARS]
        kind = (request.headers.get("x-github-event") or "")[:64]
        media = (request.headers.get("content-type") or "").split(";")[0].strip()
        if media != "application/json":
            return rejected("expected application/json", delivery, 415)
        body = await _body(request)
        if body is None:
            return rejected("body over 5 MB", delivery, 413)
        if not signature_ok(secret, body, request.headers.get("x-hub-signature-256")):
            return rejected("bad or missing signature", delivery, 401)
        if kind == "ping":
            audit.write({"event": "webhook_ping", "delivery": delivery})
            return JSONResponse({"ok": True, "pong": True})
        try:
            payload = json.loads(body)
        except ValueError:
            return rejected("not valid JSON", delivery, 400)
        events = from_github(
            kind,
            payload,
            repo=settings.repo,
            workflows=settings.workflows,
            default_branch=settings.default_branch,
        )
        results: list[dict[str, Any]] = []
        try:
            for event in events:
                event_id, new = await enqueue(store, event)
                results.append({"id": event_id, "type": event.type, "new": new})
        except StoreError as err:
            audit.write(
                {"event": "webhook_not_queued", "delivery": delivery, "error": str(err)}
            )
            logger.error("Delivery %s not queued: %s", delivery, err)
            return JSONResponse({"error": "event store unavailable"}, status_code=503)
        audit.write(
            {
                "event": "webhook_accepted",
                "delivery": delivery,
                "github_event": kind,
                "action": payload.get("action") if isinstance(payload, dict) else None,
                "events": results,
            }
        )
        for result in results:
            logger.info(
                "Delivery %s (%s): event #%s %s%s",
                delivery,
                kind,
                result["id"],
                result["type"],
                "" if result["new"] else " (duplicate, dropped)",
            )
        return JSONResponse({"ok": True, "events": results}, status_code=202)

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/github", github, methods=["POST"]),
            Route("/healthz", healthz, methods=["GET"]),
        ]
    )
