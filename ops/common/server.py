"""MCPServer with the conventions shared by every ops server.

- Every tool failure, including arguments that fail the input schema, comes
  back in the structured format of `ops.common.errors`.
- Resource handlers report anticipated failures the same way.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ToolError,
    UnexpectedToolError,
)
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, TextContent
from pydantic import ValidationError

from ops import VERSION
from ops.common.errors import ErrorCode, OpsError, from_validation_error
from ops.common.github import GitHubClient

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


def health(server: str, github: GitHubClient | None) -> dict[str, Any]:
    """What /healthz answers: no secrets, no upstream calls. `github` says how
    many requests GitHub still allows, as of its last answer (item 16b)."""
    answer: dict[str, Any] = {"status": "ok", "server": server, "version": VERSION}
    if github is not None:
        answer["github"] = github.quota.describe()
    return answer


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen = 0
    current: BaseException | None = exc
    while current is not None and seen < 10:
        yield current
        current = current.__cause__
        seen += 1


def to_ops_error(exc: BaseException) -> OpsError:
    """Find the anticipated error behind an SDK exception, if there is one."""
    for cause in _causes(exc):
        if isinstance(cause, OpsError):
            return cause
        if isinstance(cause, ValidationError):
            return from_validation_error(cause)
    if isinstance(exc, ToolError) and not isinstance(exc, UnexpectedToolError):
        # The SDK's own anticipated errors, such as an unknown tool name.
        return OpsError(ErrorCode.INVALID_INPUT, str(exc))
    return OpsError(ErrorCode.INTERNAL, "The tool failed unexpectedly.")


def error_result(error: OpsError) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=error.to_json())], is_error=True
    )


class OpsMCPServer(MCPServer):
    """An MCPServer whose tool errors all use the structured error format."""

    async def _handle_call_tool(self, ctx: Any, params: Any) -> Any:
        # Same as MCPServer._handle_call_tool (mcp 2.3.0), except for how
        # failures are reported. tests/test_cicd_server.py covers this override.
        context = Context(
            request_context=ctx,
            mcp_server=self,
            input_params=params,
            subscriptions=self._subscriptions,
        )
        try:
            return await self.call_tool(params.name, params.arguments or {}, context)
        except MCPError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure becomes a structured result
            error = to_ops_error(exc)
            if error.code is ErrorCode.INTERNAL:
                logger.exception("Tool %r failed unexpectedly", params.name)
            else:
                logger.info("Tool %r failed: %s", params.name, error.code.value)
            return error_result(error)


def resource_errors(fn: F) -> F:
    """Report an `OpsError` from a resource handler as a readable resource error."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except OpsError as err:
            raise ResourceError(err.to_json()) from err

    return wrapper  # type: ignore[return-value]
