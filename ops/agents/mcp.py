"""An agent's session with one ops server, for one job.

Lesson: MCP Client Configuration and Connection Management. The session sends
the agent's key with every request (its identity; the server decides what that
identity may do) and one correlation ID for the whole job, so the server's
audit log ties the job's calls together. Results come back as data: a tool's
structured output, or its structured error, never an exception the caller has
to parse.

When the server is slow, restarting or gone (item 16a, ops/agents/resilience.py):

- The connection lives in a task of its own. The MCP library cancels the task
  that opened a connection when that connection breaks; that must not be the
  agent's job.
- Reads are repeated, with growing random waits, on a new connection. A write
  is repeated only when nothing reached the server (the connection was
  refused). If an answer to a write got lost, the error says that it may have
  run, and the agent's next look at the real state decides.
- A call over this identity's limit (RATE_LIMITED, item 16b) never ran, so it
  goes out again, read or write, after the wait the server asked for.
- The server's circuit breaker sees every result. While it's open, calls fail
  at once with SERVER_UNAVAILABLE.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp_types import CONNECTION_CLOSED, INTERNAL_ERROR, REQUEST_TIMEOUT

from ops.agents.resilience import (
    CircuitBreaker,
    CircuitOpen,
    RetryPolicy,
    answer_limit,
    check_health,
    connection_options,
    connections_dir,
    health_client,
    note_available,
    note_unavailable,
    server_name,
)

# The servers' error codes that mean "GitHub or Prometheus failed just now".
_UPSTREAM_FAILED = {"UPSTREAM_UNAVAILABLE", "UPSTREAM_RATE_LIMITED"}
OPEN_LIMIT_S = 15.0  # the handshake: no tool runs, so it's quick
CLOSE_LIMIT_S = 5.0
# What the circuit breaker notes, in a few words.
_REASONS = {
    "SERVER_DOWN": "nothing is listening",
    "SERVER_TIMEOUT": "no answer in time",
    "CONNECTION_LOST": "the connection broke",
    "SERVER_ERROR": "it answers with errors",
}


class SessionError(Exception):
    """The server couldn't be used at all: not running, key rejected, or failing."""

    def __init__(
        self,
        code: str,
        message: str,
        remediation: str,
        *,
        outage: bool = False,
        reached: bool = True,
    ) -> None:
        super().__init__(message)
        self.code, self.message, self.remediation = code, message, remediation
        self.outage = outage  # the server failed, as opposed to refusing
        self.reached = reached  # the request may have reached it

    def __str__(self) -> str:
        return self.message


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


def _leaves(exc: BaseException | None) -> list[BaseException]:
    found: list[BaseException] = []
    stack = [exc] if exc is not None else []
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(getattr(current, "exceptions", ()) or ())
        if current.__cause__ is not None:
            stack.append(current.__cause__)
    return found


class _Gone(Exception):
    """The connection broke; the cause says how."""


class _TooSlow(Exception):
    pass


class _Connection:
    """One connection, owned by its own task from opening to closing."""

    def __init__(self, connect: Callable[[], Any]) -> None:
        self._connect = connect
        self._ready = asyncio.Event()
        self._closing = asyncio.Event()
        self._client: Client | None = None
        self._owner: asyncio.Task[None] | None = None

    async def _own(self) -> None:
        async with self._connect() as client:
            self._client = client
            self._ready.set()
            await self._closing.wait()

    async def open(self, limit_s: float) -> None:
        self._owner = asyncio.create_task(self._own())
        ready = asyncio.create_task(self._ready.wait())
        try:
            await asyncio.wait(
                {self._owner, ready},
                timeout=limit_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            ready.cancel()
        if self._owner.done():
            raise _Gone() from self._why()
        if not self._ready.is_set():
            await self.close(now=True)
            raise _TooSlow()

    def _why(self) -> BaseException | None:
        assert self._owner is not None
        return None if self._owner.cancelled() else self._owner.exception()

    async def run(
        self, request: Callable[[Client], Awaitable[Any]], limit_s: float
    ) -> Any:
        """One request. Whatever happens to the connection, the caller gets an
        answer or an exception within the limit."""
        assert self._client is not None and self._owner is not None
        call = asyncio.ensure_future(request(self._client))
        call.add_done_callback(lambda c: c.cancelled() or c.exception())
        try:
            await asyncio.wait(
                {call, self._owner},
                timeout=limit_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if call.done():
                error = call.exception()
                if error is None:
                    return call.result()
                if _broken(error):  # the owner's exception says more: wait for it
                    await asyncio.wait({self._owner}, timeout=0.5)
                if not self._owner.done():
                    raise error
            if self._owner.done():
                raise _Gone() from self._why()
            raise _TooSlow()
        finally:
            if not call.done():
                call.cancel()
                await asyncio.wait({call}, timeout=1)

    async def close(self, *, now: bool = False) -> None:
        if self._owner is None:
            return
        self._closing.set()
        if now:
            self._owner.cancel()
        done, _ = await asyncio.wait({self._owner}, timeout=CLOSE_LIMIT_S)
        if not done:
            self._owner.cancel()
            await asyncio.wait({self._owner}, timeout=1)
        if self._owner.done():
            self._why()  # closing a dead connection isn't news


def _broken(error: BaseException) -> bool:
    return isinstance(error, MCPError) and error.error.code == CONNECTION_CLOSED


class McpSession:
    def __init__(
        self,
        url: str,
        key: str,
        *,
        identity: str,
        correlation_id: str,
        read_timeout_s: float = 120.0,
        connect_timeout_s: float = 5.0,
        transport: httpx2.AsyncBaseTransport | None = None,
        retry: RetryPolicy | None = None,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """`read_timeout_s` is the agent's setting for this server: the longest
        wait for one answer, and for one call with all its retries to start
        again. `transport` runs the server inside a test: no waits between
        retries, and a breaker of its own."""
        self.url = url
        self.identity = identity
        self.correlation_id = correlation_id
        self._headers = {
            "Authorization": f"Bearer {key}",
            "X-Correlation-ID": correlation_id,
        }
        self._longest_s = read_timeout_s
        # Connecting should be instant (the servers are on this machine); a
        # tool's answer may take longer (logs, diffs, the GitHub API). Each
        # call has its own limit, so this one only has to be longer.
        self._timeout = httpx2.Timeout(connect_timeout_s, read=read_timeout_s + 5)
        self._transport = transport
        inside = transport is not None
        self._retry = retry or (RetryPolicy(base_s=0) if inside else RetryPolicy())
        self._breaker = breaker or CircuitBreaker(
            url, folder=None if inside else connections_dir()
        )
        self._sleep = sleep
        self._statuses: list[int] = []
        self._connection: _Connection | None = None
        self._tools: list[Any] | None = None
        self._listed_on: Client | None = None
        self._asked = False  # did the tool call itself go out?
        self._listed = False  # does the server list that tool for this identity?

    async def __aenter__(self) -> McpSession:
        try:
            await self._request("connecting", None, self._longest_s, repeat=True)
        except BaseException:
            await self._drop()
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._drop()

    # ---- the connection ----------------------------------------------------------

    def _connect(self) -> Any:
        async def remember(response: httpx2.Response) -> None:
            self._statuses.append(response.status_code)

        @asynccontextmanager
        async def connect() -> Any:
            async with httpx2.AsyncClient(
                headers=self._headers,
                timeout=self._timeout,
                transport=self._transport,
                **connection_options(self.url),
                event_hooks={"response": [remember]},
            ) as http:
                async with Client(
                    streamable_http_client(self.url, http_client=http)
                ) as client:
                    yield client

        return connect()

    async def _drop(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            await connection.close()

    async def _admit(self) -> None:
        """Ask the circuit breaker; after a pause, check the server's health first."""
        try:
            check_first = self._breaker.admit()
        except CircuitOpen as err:
            raise self._unavailable(str(err), err.wait_s) from None
        if check_first:
            async with health_client(self._transport, url=self.url) as http:
                health = await check_health(self.url, http)
            circuit = self._breaker.checked(health.ok, health.detail)
            if not health.ok:
                wait = max(0.0, (circuit.retry_at or 0) - time.time())
                raise self._unavailable(health.detail, wait)

    def _unavailable(self, why: str, wait_s: float) -> SessionError:
        return SessionError(
            "SERVER_UNAVAILABLE",
            f"The {server_name(self.url)} server keeps failing ({why}), so calls to it "
            f"are paused. Next check in {max(1, round(wait_s))} s.",
            "Start the server again; python -m ops.agents.health shows every server.",
            outage=True,
            reached=False,
        )

    async def _once(
        self,
        request: Callable[[Client], Awaitable[Any]] | None,
        limit_s: float,
    ) -> Any:
        await self._admit()
        self._statuses.clear()
        self._asked = False
        try:
            if self._connection is None:
                connection = _Connection(self._connect)
                await connection.open(min(limit_s, OPEN_LIMIT_S))
                self._connection = connection
            result = (
                await self._connection.run(request, limit_s)
                if request is not None
                else None
            )
        except Exception as exc:  # noqa: BLE001 - named below
            error = self._classify(exc)
            if error.outage:
                self._breaker.failed(_REASONS.get(error.code, error.message))
                await self._drop()
            else:
                self._breaker.worked()
            raise error from exc
        self._breaker.worked()
        return result

    async def _request(
        self,
        what: str,
        request: Callable[[Client], Awaitable[Any]] | None,
        limit_s: float,
        *,
        repeat: bool,
    ) -> Any:
        """One request with its retries. `repeat`: is running it twice harmless?"""
        give_up = time.monotonic() + self._longest_s
        attempt = 0
        while True:
            attempt += 1
            wait = self._retry.delay(attempt)
            try:
                result = await self._once(request, limit_s)
            except SessionError as err:
                again = (
                    err.outage
                    and err.code != "SERVER_UNAVAILABLE"
                    and (repeat or not err.reached)
                    and self._may_repeat(attempt, wait, give_up)
                    and self._breaker.read().state != "open"
                )
                if not again:
                    if err.outage:
                        note_unavailable(self.url, err.message)
                    if err.reached and err.outage and not repeat:
                        err.message += (
                            f" {what} may have run: check before doing it again."
                        )
                    raise
            else:
                note_available(self.url)
                # Over this identity's limit: refused before it ran. Or GitHub or
                # Prometheus failed behind a server that works.
                if not (_limited(result) or (repeat and _upstream_failed(result))):
                    return result
                wait = max(wait, float(result.data.get("retry_after_s") or 0))
                if wait > self._retry.longest_wait_s or not self._may_repeat(
                    attempt, wait, give_up
                ):
                    return result
            await self._sleep(wait)

    def _may_repeat(self, attempt: int, wait: float, give_up: float) -> bool:
        return attempt < self._retry.attempts and time.monotonic() + wait < give_up

    def _classify(self, exc: BaseException) -> SessionError:
        if 401 in self._statuses:
            return SessionError(
                "AGENT_KEY_REJECTED",
                f"The server at {self.url} rejected the {self.identity} key.",
                "Register the key's hash in the server's identities file "
                "(python3 ops/common/keys.py hash ...).",
            )
        leaves = _leaves(exc)
        for leaf in leaves:
            # Refused: this request was never sent. For a listed tool that is
            # the call. For any other, it could be the library's own tools/list
            # after a call that ran.
            if isinstance(leaf, (httpx2.ConnectError, ConnectionRefusedError)):
                return SessionError(
                    "SERVER_DOWN",
                    f"Nothing is answering at {self.url}.",
                    f"Start the {server_name(self.url)} server; python -m "
                    "ops.agents.health shows every server.",
                    outage=True,
                    reached=self._asked and not self._listed,
                )
        for leaf in leaves:
            if isinstance(leaf, (httpx2.TimeoutException, _TooSlow)) or (
                isinstance(leaf, MCPError) and leaf.error.code == REQUEST_TIMEOUT
            ):
                return SessionError(
                    "SERVER_TIMEOUT",
                    f"{self.url} didn't answer in time.",
                    "Look at its terminal and its audit log: it may be stuck.",
                    outage=True,
                    reached=self._asked,
                )
        if any(isinstance(leaf, (_Gone, httpx2.TransportError)) for leaf in leaves):
            return SessionError(
                "CONNECTION_LOST",
                f"The connection to {self.url} broke before the answer came.",
                "The server probably stopped or restarted: check its terminal.",
                outage=True,
                reached=self._asked,
            )
        failing = any(status >= 500 for status in self._statuses) or any(
            isinstance(leaf, MCPError)
            and leaf.error.code in (CONNECTION_CLOSED, INTERNAL_ERROR)
            for leaf in leaves
        )
        return SessionError(
            "SERVER_ERROR",
            f"Talking to {self.url} failed ({type(exc).__name__}).",
            f"Look for correlation ID {self.correlation_id} in the server's audit log.",
            outage=failing,
            reached=self._asked,
        )

    # ---- what agents use -----------------------------------------------------------

    async def tools(self) -> list[Any]:
        """The tools this identity may see (the server filters them by role)."""
        if self._tools is None:
            self._tools = await self._request(
                "tools/list", self._list, min(self._longest_s, 30.0), repeat=True
            )
        return self._tools

    async def _list(self, client: Client) -> list[Any]:
        listed = await client.list_tools(cache_mode="refresh")
        self._listed_on = client
        return list(listed.tools)

    async def prompt(self, name: str, arguments: dict[str, str] | None = None) -> str:
        """A server's prompt, as text (item 13b: a runbook from the containers server)."""
        try:
            result = await self._request(
                f"Prompt {name}",
                lambda client: client.get_prompt(name, arguments or {}),
                min(self._longest_s, 60.0),
                repeat=True,
            )
        except SessionError as err:
            refusal = next(
                (leaf for leaf in _leaves(err) if isinstance(leaf, MCPError)), None
            )
            if err.outage or err.code == "AGENT_KEY_REJECTED" or refusal is None:
                raise
            raise SessionError(  # refused by the policy, or unknown
                "PROMPT_UNAVAILABLE",
                f"{self.url} didn't give prompt {name}: {refusal}",
                f"Check the prompts that {self.identity}'s role may use in ops/policy.yaml.",
            ) from err
        return "\n\n".join(
            str(getattr(message.content, "text", "")) for message in result.messages
        )

    async def call(self, tool: str, arguments: dict[str, Any]) -> ToolOutcome:
        known = next((t for t in await self.tools() if t.name == tool), None)
        # What the server says about the tool; one it doesn't list is a write.
        read_only = bool(
            known and known.annotations and known.annotations.read_only_hint
        )

        async def ask(client: Client) -> ToolOutcome:
            if client is not self._listed_on:
                # A new connection: without this, the library lists the tools
                # after the call, and a failure there would look like the call's.
                self._tools = await self._list(client)
            self._listed = any(t.name == tool for t in self._tools or [])
            self._asked = True
            return _outcome(await client.call_tool(tool, arguments))

        return await self._request(
            tool,
            ask,
            answer_limit(tool, read_only=read_only, longest_s=self._longest_s),
            repeat=read_only,
        )


def _outcome(result: Any) -> ToolOutcome:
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


def _limited(result: Any) -> bool:
    return isinstance(result, ToolOutcome) and result.error_code == "RATE_LIMITED"


def _upstream_failed(result: Any) -> bool:
    return (
        isinstance(result, ToolOutcome)
        and isinstance(result.data, dict)
        and result.error_code in _UPSTREAM_FAILED
        and result.data.get("retry_safe") is not False
    )


class SessionGroup:
    """Several sessions as one, for the model's tool loop (item 13b): the tools
    of every server, each call sent to the server that has the tool. Each
    server still decides what this identity may see and do."""

    def __init__(self, *sessions: McpSession) -> None:
        assert sessions, "at least one session"
        self.sessions = sessions
        self.identity = sessions[0].identity
        self.correlation_id = sessions[0].correlation_id
        self._owner: dict[str, McpSession] = {}

    async def tools(self) -> list[Any]:
        found = []
        for session in self.sessions:
            for tool in await session.tools():
                if tool.name not in self._owner:  # the first server wins
                    self._owner[tool.name] = session
                    found.append(tool)
        return found

    async def call(self, tool: str, arguments: dict[str, Any]) -> ToolOutcome:
        if not self._owner:
            await self.tools()
        session = self._owner.get(tool)
        if session is None:
            return ToolOutcome(
                False, {"code": "NOT_FOUND", "message": f"No server offers {tool}."}
            )
        return await session.call(tool, arguments)
