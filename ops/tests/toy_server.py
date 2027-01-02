"""A small MCP server in its own process, for test_resilience.py to stop and start.

`python -m ops.tests.toy_server PORT FILE`: every `add_line` that runs appends
a line to FILE, so a test can count how often a write really ran.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

READ = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False)


def build(lines: Path) -> MCPServer:
    server: MCPServer = MCPServer("toy")

    def count() -> int:
        return len(lines.read_text().splitlines()) if lines.exists() else 0

    @server.tool(annotations=READ)
    async def read_lines() -> dict[str, int]:
        return {"lines": count()}

    @server.tool(annotations=READ)
    async def slow_read(seconds: float) -> dict[str, int]:
        await asyncio.sleep(seconds)
        return {"lines": count()}

    @server.tool(annotations=WRITE)
    async def add_line(then_die: bool = False) -> dict[str, int]:
        with lines.open("a") as out:
            out.write("line\n")
        if then_die:
            os._exit(1)  # the write is done; its answer never leaves
        return {"lines": count()}

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return server


if __name__ == "__main__":
    uvicorn.run(
        build(Path(sys.argv[2])).streamable_http_app(stateless_http=True),
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="critical",
    )
