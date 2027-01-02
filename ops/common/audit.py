"""Audit trail: one JSON line per tool call, resource read and prompt, plus security events.

Lesson: Security and Access Control in MCP, "Comprehensive Audit Logging".
- Structured: the same fields on every server: time, correlation ID,
  identity, role, policy version, source address, operation, parameters,
  outcome (ok, error or refused), error code and duration.
- Privacy: parameter values are masked by name and redacted by content.
- Retention and archival: the current file is `<server>.jsonl`. On the first
  write of a new day, the previous day's file is gzipped as
  `<server>-YYYY-MM-DD.jsonl.gz`; archives past the retention period
  (90 days by default) are deleted.
- Real-time monitoring: a burst of refusals, rejected keys or calls over the
  limit (an agent in a loop) writes a `security_alert` line and a warning in the server log (item 12 turns these
  into notifications).

Writes are synchronous on purpose: at this volume an audit line costs well
under a millisecond, and a security event must never sit in a buffer that a
crash could lose.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.shared.exceptions import MCPError

from ops.common import errors
from ops.common.access import FORBIDDEN, LIMITED
from ops.common.auth import current_identity
from ops.common.policy import Policy
from ops.common.redact import redact

logger = logging.getLogger(__name__)

CORRELATION_HEADER = "x-correlation-id"
_VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")
# Methods worth an audit line, and the parameter that names their target.
_AUDITED = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
_SENSITIVE_NAME = re.compile(
    r"(?i)(pass|secret|token|key|auth|credential|cookie|session)"
)
_MAX_VALUE_CHARS = 200


def mask(value: Any, name: str | None = None) -> Any:
    """Parameters as they may be stored: secret-looking names hidden, values redacted, long text cut."""
    if name is not None and _SENSITIVE_NAME.search(name):
        return "***"
    if isinstance(value, str):
        value = redact(value)[0]
        return (
            value[:_MAX_VALUE_CHARS] + "..." if len(value) > _MAX_VALUE_CHARS else value
        )
    if isinstance(value, dict):
        return {key: mask(item, str(key)) for key, item in value.items()}
    if isinstance(value, list):
        return [mask(item) for item in value[:20]]
    return value


class AuditLog:
    """Appends JSON lines to a file only the server's user can read; rotates daily."""

    def __init__(
        self,
        directory: Path,
        server: str,
        *,
        retention_days: int = 90,
        clock: Callable[[], float] = time.time,
    ) -> None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory = directory
        self.server = server
        self.path = directory / f"{server}.jsonl"
        self._retention_days = retention_days
        self._clock = clock
        self._lock = threading.Lock()
        self._file: Any = None
        if self.path.exists():
            self._day = datetime.fromtimestamp(
                self.path.stat().st_mtime, timezone.utc
            ).date()
        else:
            self._day = self._today()
        with self._lock:
            if self._day != self._today():
                self._rotate()  # left over from an earlier day
            else:
                self._open()
            self._prune()

    def _today(self) -> date:
        return datetime.fromtimestamp(self._clock(), timezone.utc).date()

    def _open(self) -> None:
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self._file = os.fdopen(fd, "a", encoding="utf-8")

    def _rotate(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        if self.path.exists() and self.path.stat().st_size > 0:
            archive = self.directory / f"{self.server}-{self._day.isoformat()}.jsonl.gz"
            counter = 1
            while archive.exists():
                archive = (
                    self.directory
                    / f"{self.server}-{self._day.isoformat()}-{counter}.jsonl.gz"
                )
                counter += 1
            with open(self.path, "rb") as source, gzip.open(archive, "wb") as target:
                shutil.copyfileobj(source, target)
            os.chmod(archive, 0o600)
            self.path.unlink()
        self._day = self._today()
        self._open()
        self._prune()

    def _prune(self) -> None:
        cutoff = self._today() - timedelta(days=self._retention_days)
        pattern = re.compile(
            rf"^{re.escape(self.server)}-(\d{{4}}-\d{{2}}-\d{{2}})(-\d+)?\.jsonl\.gz$"
        )
        for archive in self.directory.iterdir():
            match = pattern.match(archive.name)
            if match and date.fromisoformat(match.group(1)) < cutoff:
                archive.unlink()

    def write(self, event: dict[str, Any]) -> None:
        stamp = datetime.fromtimestamp(self._clock(), timezone.utc)
        record = {
            "ts": stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "server": self.server,
            **event,
        }
        line = json.dumps(record, separators=(",", ":"), default=str)
        with self._lock:
            if self._today() != self._day:
                self._rotate()
            self._file.write(line + "\n")
            self._file.flush()

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


class SecurityMonitor:
    """Spots bursts of refusals or rejected keys and records one alert per burst."""

    def __init__(
        self,
        log: AuditLog,
        *,
        threshold: int = 5,
        window_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._log = log
        self._threshold = threshold
        self._window = window_s
        self._clock = clock
        self._events: dict[tuple[str, str], deque[float]] = {}
        self._alerted: dict[tuple[str, str], float] = {}

    def record(self, kind: str, identity: str | None) -> None:
        key = (kind, identity or "unknown")
        now = self._clock()
        times = self._events.setdefault(key, deque())
        times.append(now)
        while times and now - times[0] > self._window:
            times.popleft()
        last = self._alerted.get(key)
        if len(times) >= self._threshold and (
            last is None or now - last > self._window
        ):
            self._alerted[key] = now
            self._log.write(
                {
                    "event": "security_alert",
                    "alert": f"{kind}_burst",
                    "identity": key[1],
                    "count": len(times),
                    "window_s": int(self._window),
                }
            )
            logger.warning(
                "Security alert: %d %s events for %s within %d s",
                len(times),
                kind,
                key[1],
                self._window,
            )


def _correlation_id(request: Any) -> str:
    """Take the caller's correlation ID if it looks sane, else make one."""
    headers = getattr(request, "headers", None)
    supplied = headers.get(CORRELATION_HEADER) if headers is not None else None
    if supplied and _VALID_CORRELATION_ID.match(supplied):
        return supplied
    return uuid.uuid4().hex


def _source(request: Any) -> str | None:
    client = getattr(request, "client", None)
    return getattr(client, "host", None)


# Codes that mean "the server refused to run the tool": by policy, while the
# freeze switch is on (item 7), for want of Christopher's approval (item 8), or
# because the caller made too many calls (item 16b).
_REFUSALS = frozenset(
    {
        errors.ErrorCode.PERMISSION_DENIED.value,
        errors.ErrorCode.FROZEN.value,
        errors.ErrorCode.APPROVAL_REQUIRED.value,
        errors.ErrorCode.RATE_LIMITED.value,
    }
)
# Refusals worth an alert when they come in bursts. A freeze refuses everyone.
_SUSPICIOUS = {
    errors.ErrorCode.PERMISSION_DENIED.value: "refused",
    errors.ErrorCode.RATE_LIMITED.value: "rate_limited",
}


def _outcome(result: Any) -> tuple[str, str | None]:
    """("ok", None), ("error", code) or ("refused", code) for a tool result."""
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
        code = json.loads(text)["error"]["code"]
    except (IndexError, KeyError, TypeError, AttributeError, ValueError):
        return "error", "UNKNOWN"
    return ("refused" if code in _REFUSALS else "error"), code


class AuditMiddleware:
    """MCP server middleware: wraps each request and writes its audit line."""

    def __init__(
        self,
        log: AuditLog,
        *,
        policy: Callable[[], Policy] | None = None,
        monitor: SecurityMonitor | None = None,
        identity: Callable[[], str | None] = current_identity,
    ) -> None:
        self._log = log
        self._policy = policy
        self._monitor = monitor
        self._identity = identity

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
        except MCPError as exc:
            refusals = {
                FORBIDDEN: errors.ErrorCode.PERMISSION_DENIED.value,
                LIMITED: errors.ErrorCode.RATE_LIMITED.value,
            }
            outcome = "refused" if exc.error.code in refusals else "error"
            code = refusals.get(exc.error.code, f"JSONRPC_{exc.error.code}")
            raise
        except Exception as exc:
            outcome, code = "error", type(exc).__name__
            raise
        finally:
            who = self._identity()
            policy = self._policy() if self._policy else None
            self._log.write(
                {
                    "correlation_id": cid,
                    "identity": who or "anonymous",
                    "role": policy.role_of(who) if policy else None,
                    "policy_version": policy.version if policy else None,
                    "source": _source(ctx.request),
                    "method": ctx.method,
                    "target": params.get(target_param),
                    "arguments": mask(params.get("arguments") or {}),
                    "outcome": outcome,
                    "error_code": code,
                    "duration_ms": round((time.monotonic() - started) * 1000, 1),
                }
            )
            if (
                outcome == "refused"
                and code in _SUSPICIOUS
                and self._monitor is not None
            ):
                self._monitor.record(_SUSPICIOUS[code], who)
            errors.correlation_id.reset(token)
