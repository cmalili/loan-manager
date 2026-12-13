# ops

The ops layer of Loan Manager: MCP servers, agents and tools that operate CI and a staging environment under human approval. Design: [`docs/ops/design.md`](../docs/ops/design.md).

| Path | What |
|---|---|
| `common/` | Shared by every server: structured errors, cache, identity keys, audit log, GitHub client, server base |
| `servers/cicd/` | The `cicd` MCP server ([guide](../docs/ops/cicd-server.md)) |
| `console/bridge.py` | Connects the Claude desktop app (the operator console) to a server |
| `tests/` | Unit and protocol tests; fixtures recorded from real CI runs |

It runs on the laptop under the `lmops` user with the system Python (3.10 on Pop!_OS 22.04), separately from the backend (Python 3.12 in Docker).

## Develop

From the repository root:

```bash
python3 -m venv --upgrade-deps ops/.venv
ops/.venv/bin/pip install --require-hashes -r ops/requirements.txt
ops/.venv/bin/pip install ruff==0.15.13
ops/.venv/bin/python -m unittest discover -s ops/tests -t .
ops/.venv/bin/ruff check ops && ops/.venv/bin/ruff format --check ops
```

Tests make no network calls: GitHub and GHCR are replaced by recorded responses, and servers run in process.

## Dependencies

`requirements.in` lists the direct dependencies; `requirements.txt` pins every package with its hashes, and installs use `--require-hashes`. To change a dependency, edit `requirements.in`, then regenerate the lock with the command at the top of that file and say why in the pull request.
