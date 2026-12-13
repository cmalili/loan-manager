"""Bridge from the Claude desktop app to an ops MCP server.

The desktop app runs local MCP servers as programs that talk over standard
input and output. The ops servers are HTTP services on 127.0.0.1 that require
an identity key. The desktop app starts this bridge, and the bridge forwards
each request to the server over HTTP, with the `operator-console` key.

Lesson: MCP Client Configuration and Connection Management. The bridge holds
the endpoint, the identity and the timeouts, sends a correlation ID with each
request, and keeps the last tool list on disk ("Local Capability Caching"):
while the server is down the tools stay listed, and calls fail with a clear
message instead of the server vanishing from the app.

Run from the repository root (or with PYTHONPATH set to it):

    python -m ops.console.bridge --url http://127.0.0.1:18101/mcp \\
        --key-file ~/.config/lm-ops/operator-console.key --name lm-ops-cicd
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, CallToolResult, ListToolsResult, TextContent

from ops import VERSION
from ops.common.keys import read_key_file

logger = logging.getLogger("lm-ops-bridge")


class UpstreamError(Exception):
    """The server couldn't be used: not running, key rejected, or failing."""

    def __init__(self, code: str, message: str, remediation: str) -> None:
        super().__init__(message)
        self.code, self.message, self.remediation = code, message, remediation

    def to_json(self) -> str:
        error = {
            "code": self.code,
            "message": self.message,
            "remediation": self.remediation,
            "retry_safe": True,
        }
        return json.dumps({"error": error}, indent=2)


def _leaves(exc: BaseException) -> list[BaseException]:
    """Flatten exception groups and causes (anyio wraps transport errors in groups)."""
    found: list[BaseException] = []
    stack = [exc]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(getattr(current, "exceptions", ()) or ())
        if current.__cause__ is not None:
            stack.append(current.__cause__)
    return found


def classify(exc: BaseException, url: str, statuses: list[int]) -> UpstreamError:
    """Name the failure. The SDK reports any non-2xx answer as one generic error,
    so the HTTP status codes seen during the session are passed in separately."""
    if 401 in statuses:
        return UpstreamError(
            "CONSOLE_KEY_REJECTED",
            f"The server at {url} rejected the operator-console key.",
            "Check that the key's SHA-256 (python3 ops/common/keys.py hash ...) is in the "
            "server's identities file, then restart the server.",
        )
    for leaf in _leaves(exc):
        if isinstance(leaf, (httpx2.ConnectError, ConnectionRefusedError)):
            return UpstreamError(
                "CONSOLE_SERVER_DOWN",
                f"Nothing is answering at {url}.",
                "Start the server as lmops (docs/ops/cicd-server.md), then try again.",
            )
        if isinstance(leaf, httpx2.TimeoutException):
            return UpstreamError(
                "CONSOLE_TIMEOUT",
                f"The server at {url} didn't answer in time.",
                "Try again.",
            )
    return UpstreamError(
        "CONSOLE_UPSTREAM_ERROR",
        f"Calling the server at {url} failed ({type(exc).__name__}).",
        "Check the server's log, and ~/.config/Claude/logs/mcp-server-*.log for the bridge.",
    )


class Upstream:
    def __init__(
        self,
        url: str,
        key: str,
        timeout_s: float = 30.0,
        transport: httpx2.AsyncBaseTransport
        | None = None,  # tests pass the app directly
    ) -> None:
        self.url = url
        self._key = key
        self._timeout = httpx2.Timeout(timeout_s, read=120.0)
        self._transport = transport

    @asynccontextmanager
    async def client(self) -> AsyncIterator[Client]:
        """A short session per request: no connection state to go stale, and a
        restarted server is picked up on the next call."""
        cid = f"console-{uuid.uuid4().hex[:16]}"
        headers = {"Authorization": f"Bearer {self._key}", "X-Correlation-ID": cid}
        statuses: list[int] = []

        async def remember_status(response: httpx2.Response) -> None:
            statuses.append(response.status_code)

        try:
            async with httpx2.AsyncClient(
                headers=headers,
                timeout=self._timeout,
                transport=self._transport,
                event_hooks={"response": [remember_status]},
            ) as http:
                async with Client(
                    streamable_http_client(self.url, http_client=http)
                ) as client:
                    yield client
        except MCPError:
            raise  # a JSON-RPC error from the server itself: pass it on unchanged
        except Exception as exc:  # noqa: BLE001 - reported as a structured error
            error = classify(exc, self.url, statuses)
            logger.warning("%s (correlation ID %s)", error.message, cid)
            raise error from exc


def build_bridge(upstream: Upstream, name: str, tools_cache: Path) -> Server:
    async def list_tools(ctx: Any, params: Any) -> ListToolsResult:
        try:
            async with upstream.client() as client:
                result = await client.list_tools()
        except UpstreamError as err:
            if tools_cache.is_file():
                logger.info("Server unavailable; serving the cached tool list")
                return ListToolsResult.model_validate_json(
                    tools_cache.read_text(encoding="utf-8")
                )
            raise MCPError(
                code=INTERNAL_ERROR, message=f"{err.message} {err.remediation}"
            ) from err
        tools_cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tools_cache.write_text(
            result.model_dump_json(by_alias=True, exclude_none=True), encoding="utf-8"
        )
        return result

    async def call_tool(ctx: Any, params: Any) -> CallToolResult:
        try:
            async with upstream.client() as client:
                return await client.call_tool(params.name, params.arguments or {})
        except UpstreamError as err:
            return CallToolResult(
                content=[TextContent(type="text", text=err.to_json())], is_error=True
            )

    async def forward(method: str, *args: Any) -> Any:
        try:
            async with upstream.client() as client:
                return await getattr(client, method)(*args)
        except UpstreamError as err:
            raise MCPError(
                code=INTERNAL_ERROR, message=f"{err.message} {err.remediation}"
            ) from err

    async def list_resources(ctx: Any, params: Any) -> Any:
        return await forward("list_resources")

    async def list_resource_templates(ctx: Any, params: Any) -> Any:
        return await forward("list_resource_templates")

    async def read_resource(ctx: Any, params: Any) -> Any:
        return await forward("read_resource", str(params.uri))

    async def list_prompts(ctx: Any, params: Any) -> Any:
        return await forward("list_prompts")

    async def get_prompt(ctx: Any, params: Any) -> Any:
        return await forward("get_prompt", params.name, params.arguments)

    return Server(
        name,
        version=VERSION,
        instructions=f"Operator console for the lm-ops server at {upstream.url}.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_resources=list_resources,
        on_list_resource_templates=list_resource_templates,
        on_read_resource=read_resource,
        on_list_prompts=list_prompts,
        on_get_prompt=get_prompt,
    )


async def serve(url: str, key: str, name: str, tools_cache: Path) -> None:
    server = build_bridge(Upstream(url, key), name, tools_cache)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.console.bridge", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--url", required=True, help="server endpoint, e.g. http://127.0.0.1:18101/mcp"
    )
    parser.add_argument(
        "--key-file",
        required=True,
        type=Path,
        help="this client's identity key (mode 600)",
    )
    parser.add_argument(
        "--name", default="lm-ops", help="server name shown in the Claude app"
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path("~/.cache/lm-ops"),
        help="where the tool list is kept",
    )
    args = parser.parse_args(argv)
    # Standard output carries the MCP protocol; logs go to standard error,
    # which the desktop app writes to ~/.config/Claude/logs/mcp-server-<name>.log.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        key = read_key_file(args.key_file.expanduser())
    except (OSError, ValueError) as err:
        logger.error("Can't use the key file: %s", err)
        return 2
    tools_cache = args.cache_dir.expanduser() / f"{args.name}-tools.json"
    anyio.run(serve, args.url, key, args.name, tools_cache)
    return 0


if __name__ == "__main__":
    sys.exit(main())
