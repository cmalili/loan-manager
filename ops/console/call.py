"""Call an ops MCP server as a given identity, from the command line.

For testing access rules: which tools an identity sees, and what happens when
it calls one. It uses the same connection code as the console bridge.

    python -m ops.console.call --key-file KEY_FILE tools
    python -m ops.console.call --key-file KEY_FILE call TOOL '{"argument": "value"}'

Exit code: 0 for success, 1 for a tool error (including a refusal), 2 when the
server can't be used.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx2

from ops.common.keys import read_key_file
from ops.console.bridge import Upstream, UpstreamError


async def run(
    url: str,
    key: str,
    command: str,
    tool: str | None,
    arguments: dict[str, Any],
    transport: httpx2.AsyncBaseTransport | None = None,
) -> tuple[int, Any]:
    upstream = Upstream(url, key, transport=transport)
    try:
        async with upstream.client() as client:
            if command == "tools":
                listed = await client.list_tools()
                return 0, [tool.name for tool in listed.tools]
            result = await client.call_tool(tool or "", arguments)
    except UpstreamError as err:
        return 2, json.loads(err.to_json())
    if result.is_error:
        text = result.content[0].text if result.content else "{}"
        try:
            return 1, json.loads(text)
        except ValueError:
            return 1, {"error": {"message": text}}
    return 0, result.structured_content or [
        block.model_dump() for block in result.content
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.console.call", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--url", default="http://127.0.0.1:18101/mcp")
    parser.add_argument("--key-file", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tools", help="list the tools this identity can see")
    call = sub.add_parser("call", help="call one tool")
    call.add_argument("tool")
    call.add_argument("arguments", nargs="?", default="{}", help="JSON object")
    args = parser.parse_args(argv)
    try:
        key = read_key_file(args.key_file.expanduser())
        arguments = json.loads(getattr(args, "arguments", "{}"))
    except (OSError, ValueError) as err:
        print(err, file=sys.stderr)
        return 2
    code, output = anyio.run(
        run, args.url, key, args.command, getattr(args, "tool", None), arguments
    )
    print(json.dumps(output, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
