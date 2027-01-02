"""Structured errors for the ops MCP servers.

Lesson: MCP Server Design Patterns for Infrastructure, "Structured Error
Responses". Every failure a tool reports carries a stable code, a message, a
suggested fix and whether retrying is safe, so an agent can decide what to do
next without parsing prose. Tools raise `OpsError`; `ops.common.server` turns
it into an MCP error result.
"""

from __future__ import annotations

import contextvars
import enum
import json
from typing import Any

from pydantic import ValidationError

# Set for each request by the audit middleware. Error payloads include it, so a
# failure a client sees can be found in the server's audit log.
correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)


class ErrorCode(str, enum.Enum):
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    RATE_LIMITED = "RATE_LIMITED"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    UPSTREAM_RATE_LIMITED = "UPSTREAM_RATE_LIMITED"
    UPSTREAM_AUTH_FAILED = "UPSTREAM_AUTH_FAILED"
    UPSTREAM_PERMISSION_DENIED = "UPSTREAM_PERMISSION_DENIED"
    CONFLICT = "CONFLICT"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    FROZEN = "FROZEN"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    INTERNAL = "INTERNAL"


# Default remediation and retry advice for each code. Callers can override both.
_DEFAULTS: dict[ErrorCode, tuple[str, bool]] = {
    ErrorCode.INVALID_INPUT: ("Fix the listed arguments and call again.", False),
    ErrorCode.NOT_FOUND: (
        "Check the identifier; get_pipeline_status lists recent runs and their IDs.",
        False,
    ),
    ErrorCode.PERMISSION_DENIED: (
        "This identity's role doesn't allow it. If it should, change ops/policy.yaml "
        "(reviewed in a pull request); the servers reload it without a restart.",
        False,
    ),
    ErrorCode.RATE_LIMITED: (
        "The call was not run. Wait until retry_after_s has passed, then go on. If "
        "you are repeating the same call, stop and report it.",
        True,
    ),
    ErrorCode.UPSTREAM_UNAVAILABLE: (
        "Retry in a minute. The upstream service is unreachable or failing.",
        True,
    ),
    ErrorCode.UPSTREAM_RATE_LIMITED: (
        "Wait until retry_after_s has passed, then retry.",
        True,
    ),
    ErrorCode.UPSTREAM_AUTH_FAILED: (
        "An operator must check the server's GitHub credential "
        "(App ID, private key, installation).",
        False,
    ),
    ErrorCode.UPSTREAM_PERMISSION_DENIED: (
        "An operator must grant the missing permission to the server's GitHub App.",
        False,
    ),
    ErrorCode.CONFLICT: (
        "The target isn't in a state that allows this (for example, the run is still "
        "running, or it passed). Check its state with get_pipeline_status first.",
        False,
    ),
    ErrorCode.BUDGET_EXHAUSTED: (
        "This failure has used its retry budget. Escalate it (escalate_failure) "
        "instead of retrying.",
        False,
    ),
    ErrorCode.APPROVAL_REQUIRED: (
        "Ask for one with request_approval (same action and target), wait until "
        "Christopher approves it in GitHub, then call again. An approval works once.",
        False,
    ),
    ErrorCode.FROZEN: (
        "An operator froze all writes (python -m ops.events freeze status shows why). "
        "Stop and report; don't retry until the freeze is lifted.",
        False,
    ),
    ErrorCode.INTERNAL: (
        "Report it with the correlation_id. Retrying is unlikely to help.",
        False,
    ),
}

# Failures where cached data, clearly marked stale, beats no answer at all.
DEGRADABLE = frozenset(
    {ErrorCode.UPSTREAM_UNAVAILABLE, ErrorCode.UPSTREAM_RATE_LIMITED}
)


class OpsError(Exception):
    """An anticipated failure, reported to the client in a fixed shape."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        remediation: str | None = None,
        retry_safe: bool | None = None,
        retry_after_s: int | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        default_fix, default_retry = _DEFAULTS[code]
        self.code = code
        self.message = message
        self.remediation = remediation or default_fix
        self.retry_safe = default_retry if retry_safe is None else retry_safe
        self.retry_after_s = retry_after_s
        self.context = context or {}

    @property
    def degradable(self) -> bool:
        return self.code in DEGRADABLE

    def to_payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
            "remediation": self.remediation,
            "retry_safe": self.retry_safe,
        }
        if self.retry_after_s is not None:
            error["retry_after_s"] = self.retry_after_s
        if self.context:
            error["context"] = self.context
        cid = correlation_id.get()
        if cid:
            error["correlation_id"] = cid
        return {"error": error}

    def to_json(self) -> str:
        return json.dumps(self.to_payload(), indent=2)


def invalid_input(message: str, **context: Any) -> OpsError:
    return OpsError(ErrorCode.INVALID_INPUT, message, context=context or None)


def from_validation_error(exc: ValidationError) -> OpsError:
    """Describe schema failures by field. Rejected values are not echoed back."""
    problems = [
        {
            "field": ".".join(str(part) for part in err["loc"]) or "(arguments)",
            "problem": err["msg"],
        }
        for err in exc.errors()
    ]
    return OpsError(
        ErrorCode.INVALID_INPUT,
        "The arguments don't match the tool's input schema.",
        context={"problems": problems},
    )
