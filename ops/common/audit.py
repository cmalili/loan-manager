"""Audit trail skeleton: one JSON line per tool call, resource read and prompt.

Lesson: Security and Access Control in MCP, "Comprehensive Audit Logging"
(structured JSON with time, identity, operation, parameters, result, errors,
and a request ID for correlation). Item 4 adds roles, masking of sensitive
parameters, rotation and retention.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops.common import errors
from ops.common.auth import current_identity

CORRELATION_HEADER = "x-correlation-id"
_VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")
# Methods worth an audit line, and the parameter that names their target.
_AUDITED = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
_MAX_VALUE_CHARS = 200


class AuditLog:
    """Appends JSON lines to a file that only the server's user can read."""

    def __init__(self, path: Path, server: str) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self._file = os.fdopen(fd, "a", encoding="utf-8")
        self._lock = threading.Lock()
        self.path = path
        self.server = server

    def write(self, event: dict[str, Any]) -> None:
        record = {
            "ts": datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "server": self.server,
            **event,
        }
        line = json.dumps(record, separators=(",", ":"), default=str)
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()

    def close(self) -> None:
        self._file.close()


def _correlation_id(request: Any) -> str:
    """Take the caller's correlation ID if it looks sane, else make one."""
    headers = getattr(request, "headers", None)
    supplied = headers.get(CORRELATION_HEADER) if headers is not None else None
    if supplied and _VALID_CORRELATION_ID.match(supplied):
        return supplied
    return uuid.uuid4().hex


def _shorten(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_VALUE_CHARS:
        return value[:_MAX_VALUE_CHARS] + "..."
    if isinstance(value, dict):
        return {key: _shorten(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten(item) for item in value[:20]]
    return value


def _outcome(result: Any) -> tuple[str, str | None]:
    """("ok", None), or ("error", code) for an error result from errors.py."""
    if isinstance(result, dict):
        is_error, content = result.get("isError"), result.get("content")
    else:
        is_error, content = (
            getattr(result, "is_error", False),
            getattr(result, "content", None),
        )
    if not is_error:
        return "ok", None
    try:
        first = content[0]
        text = first["text"] if isinstance(first, dict) else first.text
        return "error", json.loads(text)["error"]["code"]
    except (IndexError, KeyError, TypeError, AttributeError, ValueError):
        return "error", "UNKNOWN"


class AuditMiddleware:
    """MCP server middleware: wraps each request and writes its audit line."""

    def __init__(self, log: AuditLog) -> None:
        self._log = log

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        target_param = _AUDITED.get(ctx.method)
        if target_param is None:
            return await call_next(ctx)
        cid = _correlation_id(ctx.request)
        token = errors.correlation_id.set(cid)
        params = dict(ctx.params or {})
        started = time.monotonic()
        outcome, code = "error", "INTERNAL"
        try:
            result = await call_next(ctx)
            outcome, code = _outcome(result)
            return result
        except Exception as exc:
            outcome, code = "error", type(exc).__name__
            raise
        finally:
            self._log.write(
                {
                    "correlation_id": cid,
                    "identity": current_identity() or "anonymous",
                    "method": ctx.method,
                    "target": params.get(target_param),
                    "arguments": _shorten(params.get("arguments") or {}),
                    "outcome": outcome,
                    "error_code": code,
                    "duration_ms": round((time.monotonic() - started) * 1000, 1),
                }
            )
            errors.correlation_id.reset(token)
