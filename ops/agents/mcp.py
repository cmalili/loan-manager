"""An agent's session with one ops server, for one job.

Lesson: MCP Client Configuration and Connection Management. The session sends
the agent's key with every request (its identity; the server decides what that
identity may do) and one correlation ID for the whole job, so the server's
audit log ties the job's calls together. Results come back as data: a tool's
structured output, or its structured error, never an exception the caller has
to parse.
"""

from __future__ import annotations

import json
import re
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


class SessionError(Exception):
    """The server couldn't be used at all: not running, key rejected, or failing."""

    def __init__(self, code: str, message: str, remediation: str) -> None:
        super().__init__(message)
        self.code, self.message, self.remediation = code, message, remediation


@dataclass
class ToolOutcome:
    ok: bool
    data: Any  # structured output, or the error object ({"code", "message", ...})

    @property
    def error_code(self) -> str | None:
        return None if self.ok else (self.data or {}).get("code")


# The servers' audit middleware accepts the same shape (ops/common/audit.py).
VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")


def correlation_id(agent: str, subject: str) -> str:
    short = agent.removesuffix("-staging").removesuffix("-agent")
    return f"{short}-{subject}-{uuid.uuid4().hex[:8]}"


def _leaves(exc: BaseException) -> list[BaseException]:
    found, stack = [], [exc]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(getattr(current, "exceptions", ()) or ())
        if current.__cause__ is not None:
            stack.append(current.__cause__)
    return found


class McpSession:
    def __init__(
        self,
        url: str,
        key: str,
        *,
        identity: str,
        correlation_id: str,
        timeout_s: float = 30.0,
        read_timeout_s: float = 120.0,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url
        self.identity = identity
        self.correlation_id = correlation_id
        self._headers = {
            "Authorization": f"Bearer {key}",
            "X-Correlation-ID": correlation_id,
        }
        # Connecting should be instant (the servers are on this machine); a
        # tool's answer may take longer (logs, diffs, the GitHub API).
        self._timeout = httpx2.Timeout(timeout_s, read=read_timeout_s)
        self._transport = transport
        self._statuses: list[int] = []
        self._stack: AsyncExitStack | None = None
        self._client: Client | None = None
        self._tools: list[Any] | None = None

    async def __aenter__(self) -> McpSession:
        async def remember(response: httpx2.Response) -> None:
            self._statuses.append(response.status_code)

        stack = AsyncExitStack()
        try:
            http = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers=self._headers,
                    timeout=self._timeout,
                    transport=self._transport,
                    event_hooks={"response": [remember]},
                )
            )
            self._client = await stack.enter_async_context(
                Client(streamable_http_client(self.url, http_client=http))
            )
        except BaseException as exc:
            await stack.aclose()
            raise self._classify(exc) from exc
        self._stack = stack
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._stack is not None:
            try:
                await self._stack.aclose()
            except Exception:  # noqa: BLE001 - closing a dead connection isn't news
                pass

    def _classify(self, exc: BaseException) -> SessionError:
        if 401 in self._statuses:
            return SessionError(
                "AGENT_KEY_REJECTED",
                f"The server at {self.url} rejected the {self.identity} key.",
                "Register the key's hash in the server's identities file "
                "(python3 ops/common/keys.py hash ...).",
            )
        for leaf in _leaves(exc):
            if isinstance(leaf, (httpx2.ConnectError, ConnectionRefusedError)):
                return SessionError(
                    "SERVER_DOWN",
                    f"Nothing is answering at {self.url}.",
                    "Start the server (docs/ops/cicd-server.md), then run the agent again.",
                )
            if isinstance(leaf, httpx2.TimeoutException):
                return SessionError(
                    "SERVER_TIMEOUT", f"{self.url} didn't answer in time.", "Try again."
                )
        return SessionError(
            "SERVER_ERROR",
            f"Talking to {self.url} failed ({type(exc).__name__}).",
            f"Look for correlation ID {self.correlation_id} in the server's audit log.",
        )

    async def tools(self) -> list[Any]:
        """The tools this identity may see (the server filters them by role)."""
        if self._tools is None:
            assert self._client is not None, "use the session in `async with`"
            try:
                self._tools = list((await self._client.list_tools()).tools)
            except Exception as exc:  # noqa: BLE001
                raise self._classify(exc) from exc
        return self._tools

    async def call(self, tool: str, arguments: dict[str, Any]) -> ToolOutcome:
        assert self._client is not None, "use the session in `async with`"
        try:
            result = await self._client.call_tool(tool, arguments)
        except Exception as exc:  # noqa: BLE001
            raise self._classify(exc) from exc
        if result.is_error:
            text = result.content[0].text if result.content else "{}"
            try:
                return ToolOutcome(
                    False, json.loads(text).get("error") or {"message": text}
                )
            except (ValueError, AttributeError):
                return ToolOutcome(False, {"code": "UNKNOWN", "message": text})
        if result.structured_content is not None:
            return ToolOutcome(True, result.structured_content)
        texts = [getattr(block, "text", "") for block in result.content]
        return ToolOutcome(True, {"text": "\n".join(texts)})
