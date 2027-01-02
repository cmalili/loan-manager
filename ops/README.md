# ops

The ops layer of Loan Manager: MCP servers, agents and tools that operate CI and a staging environment under human approval. Design: [`docs/ops/design.md`](../docs/ops/design.md).

| Path | What |
|---|---|
| `policy.yaml` | Who may do what: roles and grants ([access control](../docs/ops/access-control.md)) |
| `common/` | Shared code: structured errors, cache, identity keys, settings files, policy, access checks, audit log, redaction, GitHub and GHCR clients, server base; the ops store (`store.py`) and the write guard (`guard.py`: freeze switch and hourly budgets); risk scores (`risk.py`) and approvals bound to fingerprints (`approvals.py`, [guide](../docs/ops/approvals.md)); the Docker Engine client (`docker.py`) and the deployment records (`deployments.py`); saved Terraform plans (`plans.py`); Prometheus's read API (`prometheus.py`) and ntfy (`ntfy.py`) |
| `servers/cicd/` | The `cicd` MCP server ([guide](../docs/ops/cicd-server.md)); failure rules in `failures.py` ([incident agent](../docs/ops/incident-agent.md)); the approval tools in `approvals.py` ([approvals](../docs/ops/approvals.md)); CI metrics (`get_ci_metrics`, [guide](../docs/ops/pipeline-metrics.md)) |
| `servers/git/` | The `git` MCP server: pull request review tools ([guide](../docs/ops/pr-review.md)) and Git operations ([guide](../docs/ops/git-operations.md)) |
| `servers/containers/` | The `containers` MCP server: staging's status, logs, health, backups, deploys and rollbacks ([guide](../docs/ops/containers.md)); restarts and rollback requests during an incident ([guide](../docs/ops/incident-powers.md)) |
| `servers/monitoring/` | The `monitoring` MCP server: Prometheus's alerts and metrics, delivery metrics, ntfy notifications and incidents in the private incidents repository ([guide](../docs/ops/monitoring-server.md)) |
| `servers/iac/` | The `iac` MCP server: Terraform plans, approved applies and drift checks ([guide](../docs/ops/iac-server.md)); running Terraform and reading its plans in `terraform.py` |
| `scanners/` | The merge gate's scanners and the project rules, run by CI and the `git` server |
| `agents/` | The agent runtime (settings, MCP sessions, model calls, spending cap), `incident-agent-staging` (pipeline failures, [guide](../docs/ops/incident-agent.md); staging incidents in `incident_staging.py`, [guide](../docs/ops/staging-incidents.md)), `pr-review-agent` ([guide](../docs/ops/pr-review.md)), `deployment-agent-staging` (deploys and the rollbacks incidents ask for, [guide](../docs/ops/deployment-agent.md)) and `monitoring-agent-staging` ([guide](../docs/ops/monitoring-agent.md)); their hourly work with the `iac` server in `platform.py` and `drift.py` ([guide](../docs/ops/platform-agents.md)); what they do when a server fails in `resilience.py` and `health.py` ([guide](../docs/ops/resilience.md)) |
| `events/` | The event system: queue, webhook receiver, poller, dispatcher with its timers and the monitoring heartbeat, freeze command ([guide](../docs/ops/events.md)) |
| `../docs/ops/git-operations.md` | Branches, commits, pull requests, conflict checks, merges, branch cleanup and release tags on the `git` server (item 14a) |
| `../docs/ops/repo-health.md` | The agents' release tags and weekly branch cleanup, repository health on the dashboard and in the digest (item 14b) |
| `../docs/ops/runbooks/` | Staging runbooks, served by the containers server for incidents ([incident powers](../docs/ops/incident-powers.md)); the incident agent works incidents with them ([staging incidents](../docs/ops/staging-incidents.md)) |
| `metrics/` | The metrics exporter: CI and delivery metrics written as files for Prometheus ([guide](../docs/ops/pipeline-metrics.md)); each tool's latency from the audit logs in `latency.py` ([guide](../docs/ops/performance.md)) |
| `bench/` | The load test: two versions of the servers side by side, against a stand-in GitHub ([guide](../docs/ops/performance.md)) |
| `console/bridge.py` | Connects the Claude desktop app (the operator console) to a server |
| `console/call.py` | Calls a server as any identity, from the command line (testing access rules) |
| `tests/` | Unit and protocol tests; fixtures recorded from real CI runs |

It runs on the laptop under the `lmops` user with the system Python (3.10 on Pop!_OS 22.04), separately from the backend (Python 3.12 in Docker).

The databases it uses (the ops store, staging's PostgreSQL) and the GitHub settings that govern it are Terraform configurations in `infra/terraform` ([platform guide](../docs/ops/platform.md)).

## Develop

From the repository root:

```bash
python3 -m venv --upgrade-deps ops/.venv
ops/.venv/bin/pip install --require-hashes -r ops/requirements.txt
ops/.venv/bin/pip install ruff==0.15.13
ops/.venv/bin/python -m unittest discover -s ops/tests -t .
ops/.venv/bin/ruff check ops && ops/.venv/bin/ruff format --check ops
```

Tests make no network calls: GitHub, GHCR and the model API are replaced by recorded or scripted responses, and servers run in process.

The ops store tests (queue, freeze switch, budgets) need a PostgreSQL database they may wipe. Without one they are skipped. With one:

```bash
LM_OPS_TEST_STORE_DB=lmops_ops_test LM_OPS_TEST_STORE_PORT=15432 LM_OPS_TEST_STORE_PASSWORD=... \
  ops/.venv/bin/python -m unittest discover -s ops/tests -t .
```

CI's `ops` job runs them against a PostgreSQL service.

## Dependencies

`requirements.in` lists the direct dependencies; `requirements.txt` pins every package with its hashes, and installs use `--require-hashes`. To change a dependency, edit `requirements.in`, then regenerate the lock with the command at the top of that file and say why in the pull request.
