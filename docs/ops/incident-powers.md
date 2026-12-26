# Incident-only powers: restarts, rollback requests, runbooks (item 13a)

During an incident the monitoring server opened, the incident agent may restart staging's backend or frontend, and ask for a rollback. The `containers` server checks for itself, with GitHub, before each of those actions. Outside an incident they're refused. Deploys wait while an incident is open. Three runbooks say what to check, what to do and when to hand over to Christopher.

This is the server side. From item 13b the incident agent works incidents with these tools on its own ([`staging-incidents.md`](staging-incidents.md)), and the deployment agent handles rollback requests. The demo below calls the tools by hand, as built in item 13a; with item 13b running, the agent restarts the backend before you can.

Lesson: Security and Access Control in MCP (incident response agents, contextual authorization). Design: sections 4.5 and 5.3, decisions D66 to D71.

## How it fits

```mermaid
flowchart LR
    IA["incident-agent-staging<br/>(item 13b)"] -->|"restart_service<br/>request_rollback"| CO["containers server<br/>127.0.0.1:18104"]
    CO -->|"is the incident open, and did<br/>the monitoring server open it?"| GH["loan-manager-incidents<br/>(read as lm-ops-reader)"]
    CO -->|"stop, start, wait for /ready"| ST["staging backend, frontend"]
    CO -->|"rollback_requested"| Q[("event queue")] -->|"item 13b"| DA["deployment agent"] -->|"approval, then rollback"| CO
    MO["monitoring server"] -->|"incident_updated"| Q
```

## What's new

| Where | What |
|---|---|
| `restart_service(service, incident, reason)` (containers) | Restarts `backend` or `frontend`. Only the incident agent may call it, and only while the named incident is open and the monitoring server opened it. At most 2 restarts per service per incident. Never during a deploy. It runs in the background: `get_deployment_status` follows it |
| `request_rollback(incident, reason)` (containers) | During an open incident, picks the last good commit and queues `rollback_requested` for the deployment agent. From item 13b, the deployment agent asks you to approve it, then rolls back. Incident agent only |
| `plan_deploy` (containers) | A new blocker while an incident is open: `incident #N is open: deploys wait until it's resolved (a rollback may go ahead)` |
| `containers://runbooks/staging-down`, `database-down`, `high-error-rate` | The runbooks in `docs/ops/runbooks`, read from `master`, with a prompt for each (`runbook-staging-down` and so on). The incident agent and everyone who reads (the console, the monitor) can open them |
| `update_incident` (monitoring) | An entry from anyone but the incident agent queues `incident_updated`, such as the monitoring agent's "Cleared by …" |
| Events | `incident_updated` and `rollback_requested`. Before item 13b nothing handled them, and the dispatcher logged `nothing handles … yet`; from item 13b the incident agent and the deployment agent take them |

## The checks, in order

For `restart_service`:

1. **The policy:** the incident role holds it `when: [incident_open]`. The server asks GitHub whether any incident the monitoring server opened is open (cached 30 seconds). If none is, the call is refused with `PERMISSION_DENIED … condition not met: incident_open` and audited as refused. The tool never runs.
2. **The freeze switch and the budget:** the incident agent may make 10 writes an hour.
3. **The named incident, read from GitHub now:**
   - it must be an issue the monitoring server's App opened, with its marker, or the call gets `NOT_FOUND`. A copied marker in an issue anyone else opens doesn't count (design T2).
   - it must still be open, or the call gets `CONFLICT`.
4. **Limits:** something must be deployed, and this service must have had fewer than 2 restarts in this incident. Failed restarts count.
5. **The deploy lock:** a restart is a deployment of kind `restart` (D67), so it waits for a running deploy or rollback, and they wait for it.
6. **Only then:** stop the container (30 seconds' grace), start it, and wait for `/ready` and the login page.

`request_rollback` runs checks 1 to 3. It then picks the newest commit that deployed successfully, other than the current one and any commit a rollback has gone back from. If there's none, it refuses.

## Set it up

1. **lm-ops-reader may read issues** (browser):
   1. Open https://github.com/settings/apps/lm-ops-reader/permissions. Under **Repository permissions**, set **Issues** to **Read-only**, then **Save changes** at the bottom.
   2. Open https://github.com/settings/installations and click **Configure** next to `lm-ops-reader`. Accept the new permission: GitHub shows a banner asking you to review the update.
   3. On the same page, under **Repository access** (**Only select repositories**), add `loan-manager-incidents` next to `loan-manager`, then **Save**.
2. **Update, and move the ops store to schema 5** (as `lmops`):
   ```bash
   sudo machinectl shell lmops@
   ```
   ```bash
   cd ~/loan-manager && git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env init
   ```
   Expected: `Ops store schema 5: applied step(s) [5].`
3. **Check the containers server:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env --check
   ```
   Expected, among the other lines: `Incidents (cmalili/loan-manager-incidents): OK. None open, so restart_service and request_rollback are refused.`
4. **Restart three things** (each: Ctrl+C in its terminal, then start it again). The containers server picks up the new tools, the monitoring server starts queueing `incident_updated`, and the dispatcher learns the new event types:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.monitoring --env-file ~/.config/lm-ops/monitoring.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```

## Demo (screenshot 2 for item 13a)

As `lmops`, with the servers, the dispatcher and the monitoring agent running. Set these once:

```bash
PY=~/.local/share/lm-ops/venv/bin/python
CON="--url http://127.0.0.1:18104/mcp --key-file $HOME/.config/lm-ops/keys/incident-agent-staging.key"
INC="--url http://127.0.0.1:18103/mcp --key-file $HOME/.config/lm-ops/keys/incident-agent-staging.key"
```

1. **Refused outside an incident.** With no incident open:
   ```bash
   $PY -m ops.console.call $CON call restart_service '{"service": "backend", "incident": 1, "reason": "item 13a demo: no incident is open"}'
   ```
   Expected: `PERMISSION_DENIED`, ending `condition not met: incident_open`. The audit line shows the refusal:
   ```bash
   tail -1 ~/.local/state/lm-ops/audit/containers.jsonl
   ```
   It has `"target": "restart_service"` and `"outcome": "refused"`.
2. **An incident, opened the real way.** Stop the backend:
   ```bash
   docker stop lmops-staging-backend
   ```
   Within about 7 minutes the monitoring agent sends the urgent push and opens an incident. Find its number:
   ```bash
   $PY -m ops.console.call $INC call get_incidents '{"state": "open"}'
   N=3   # the number it shows
   ```
3. **Deploys wait.** Plan a deploy of `master` with the deployment agent's key:
   ```bash
   SHA=$(git -C ~/loan-manager rev-parse origin/master)
   $PY -m ops.console.call --url http://127.0.0.1:18104/mcp --key-file ~/.config/lm-ops/keys/deployment-agent-staging.key call plan_deploy "{\"sha\": \"$SHA\"}"
   ```
   `blockers` includes `incident #N is open: deploys wait until it's resolved (a rollback may go ahead)`.
4. **The restart, now allowed:**
   ```bash
   $PY -m ops.console.call $CON call restart_service "{\"service\": \"backend\", \"incident\": $N, \"reason\": \"item 13a demo: the backend container stopped\"}"
   ```
   Expected: a `deployment_id` and `"restarts_left": 1`. Follow it, using that ID:
   ```bash
   ID=12   # the deployment_id it shows
   $PY -m ops.console.call $CON call get_deployment_status "{\"deployment_id\": $ID}"
   ```
   Expected: `"kind": "restart"`, `"status": "succeeded"`, steps `restart` and `ready`, and the summary `Restart #ID of backend (incident #N): back and ready, at …`. Staging is up again. The monitoring agent's next run sends `Resolved: …` and adds "Cleared by …" to the incident. That entry queues `incident_updated`, which the dispatcher skipped until item 13b.
5. **Close the incident** as the incident agent, after the `Resolved` push:
   ```bash
   $PY -m ops.console.call $INC call resolve_incident "{\"number\": $N, \"summary\": \"The backend container was stopped for the item 13a demo; one restart_service brought it back.\", \"reason\": \"alerts cleared\"}"
   ```
6. **Screenshot 2, one image:** the terminal with step 1's refusal and step 4's restart record (`get_deployment_status`).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check`: `Incidents (…): FAILED`, `Resource not accessible by integration` or `Not Found` | lm-ops-reader lacks Issues: read or isn't installed on `loan-manager-incidents`: setup step 1 |
| `the ops store has schema version 4, this code needs 5` | Setup step 2 (`init`) |
| `PERMISSION_DENIED … condition not met: incident_open` while an incident is open | It's cached for 30 seconds: try again. Or GitHub didn't answer: `--check` says so |
| `NOT_FOUND … isn't an incident` | The number isn't one of the monitoring server's incidents: `get_incidents` lists them |
| `CONFLICT … the most one incident allows (2)` | Restarting again won't help: a rollback (`request_rollback`) if the last deploy caused it, or a person |
| `CONFLICT … Deploy #N is running` | A restart waits for the deploy; try again when it's done |
| A deploy is blocked by `incident #N is open` after the incident is over | Resolve the incident (`resolve_incident`); the next green `master` deploys, or run the deployment agent with `--master` |

## Limits

- **By hand in item 13a.** Item 13b's agents call these tools on their own ([`staging-incidents.md`](staging-incidents.md)).
- **A restart fixes a stopped or stuck process,** not a missing container, the database, or a bad deploy. The runbooks say what to do instead.
- **Deploys wait during an incident,** and the deployment agent doesn't retry them afterwards: the next green `master` deploys, or the deployment agent's `--master` does.
- **The condition is cached for 30 seconds.** The tool's own check of the named incident always reads GitHub.
