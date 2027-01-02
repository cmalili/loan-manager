"""Start one version's server against the stand-in GitHub (ops/bench).

  python .../ops/bench/launch.py CODE_DIR SERVER ENV_FILE API_URL

CODE_DIR holds the `ops` package to run, which may be older than this file, so
this imports nothing from `ops` before the path is set. The servers have no
setting for GitHub's address, on purpose: a setting could send the server's
token elsewhere. So the address is replaced here, in a process that has only a
made-up token.

Cached answers expire 10 times sooner, so "a minute later" is a few seconds.
"""

from __future__ import annotations

import importlib
import sys

FASTER = 10


def main(code: str, server: str, env_file: str, api_url: str) -> int:
    sys.path[0] = code  # instead of this file's folder
    github = importlib.import_module("ops.common.github")
    defaults = github.GitHubClient.__init__.__kwdefaults__
    defaults["api_url"] = api_url
    defaults["status_url"] = f"{api_url}/_bench"
    service = importlib.import_module(f"ops.servers.{server}.service")
    for name in service.TTL:
        service.TTL[name] /= FASTER
    return importlib.import_module(f"ops.servers.{server}.__main__").main(
        ["--env-file", env_file]
    )


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:5]))
